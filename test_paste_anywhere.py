"""Tests that never touch the real clipboard or clips folder. Run: py -m pytest"""
import io
import struct
import subprocess
import time
from collections import deque
from pathlib import Path

import pytest
import win32clipboard
import win32con
from PIL import Image

import paste_anywhere as pa


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(pa, "CLIPS_DIR", tmp_path / "clips")
    monkeypatch.setattr(pa, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(pa, "LOG_FILE", tmp_path / "state" / "bridge.log")
    monkeypatch.delenv("PASTE_ANYWHERE_MAX_EDGE", raising=False)


def dib(img):
    buf = io.BytesIO()
    img.save(buf, "BMP")
    return buf.getvalue()[14:]


def png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def png_format():
    return win32clipboard.RegisterClipboardFormat("PNG")


def test_bitmap_becomes_an_identical_png():
    img = Image.effect_noise((321, 77), 60).convert("RGB")
    out = Image.open(io.BytesIO(pa.clip_to_png({win32con.CF_DIB: dib(img)})))
    assert out.size == img.size
    assert out.convert("RGB").tobytes() == img.tobytes()


def test_a_png_that_fits_is_used_as_it_is():
    original = png(Image.new("RGBA", (50, 40), (1, 2, 3, 0)))
    assert pa.clip_to_png({win32con.CF_DIB: b"", png_format(): original}) == original


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P", "L"])
def test_oversized_images_are_downscaled(mode):
    clip = {win32con.CF_DIB: b"", png_format(): png(Image.new(mode, (5152, 1000)))}
    assert Image.open(io.BytesIO(pa.clip_to_png(clip))).size == (2576, 500)


def test_max_edge_zero_disables_downscaling(monkeypatch):
    monkeypatch.setenv("PASTE_ANYWHERE_MAX_EDGE", "0")
    img = Image.new("RGB", (3000, 10))
    assert Image.open(io.BytesIO(pa.clip_to_png({win32con.CF_DIB: dib(img)}))).size == (3000, 10)


def test_hdrop_lists_every_file():
    paths = [Path("C:/a b/one.png"), Path("C:/ünï/two.png")]
    data = pa.build_hdrop(paths)
    offset, _, _, _, wide = struct.unpack("Iiiii", data[:20])
    assert (offset, wide) == (20, 1)
    assert data[20:].decode("utf-16-le") == "\0".join(str(p) for p in paths) + "\0\0"


def test_path_text():
    assert pa.path_text([Path("C:/a b/one.png")]) == "C:/a b/one.png"
    assert pa.path_text([Path("C:/x/1.png"), Path("C:/a b/2.png")]) == 'C:/x/1.png "C:/a b/2.png"'


def test_last_batch_stops_at_the_first_long_gap():
    clips = [(1000, "d"), (900, "c"), (850, "b"), (600, "a")]
    assert pa.last_batch(clips, gap=120) == ["b", "c", "d"]
    assert pa.last_batch([], gap=120) == []


def test_hotkey():
    assert pa.parse_hotkey("win+shift+d") == (12, ord("D"))
    for bad in ("a", "ctrl+f12", ""):
        with pytest.raises(ValueError):
            pa.parse_hotkey(bad)


def test_saving_twice_in_a_second_keeps_both():
    a, b = pa.save_clip(b"1"), pa.save_clip(b"2")
    assert a != b and a.read_bytes() == b"1" and b.read_bytes() == b"2"
    assert not list(pa.CLIPS_DIR.glob("*.part"))


def test_gives_up_when_another_program_fights_back(monkeypatch):
    pa._publishes.clear()
    assert [pa.being_fought(b"x") for _ in range(4)] == [False, False, False, True]
    pa._publishes.clear()
    assert [pa.being_fought(bytes([i])) for i in range(6)] == [False] * 6


class FakeLink:
    def __init__(self, bad=()):
        self.bad, self.copied = bad, []

    def copy(self, path):
        if not path.exists() or path in self.bad:
            raise ConnectionError("cannot copy")
        self.copied.append(path)


def test_one_bad_clip_does_not_block_the_others():
    a, b, c = (pa.save_clip(x) for x in (b"1", b"2", b"3"))
    pending = deque((p, time.time()) for p in (a, b, c))
    link = FakeLink(bad=[c])
    results = [pa.send_newest(link, pending) for _ in range(3)]
    assert results == ["cannot copy", True, True]
    assert link.copied == [b, a]
    assert [p for p, _ in pending] == [c]


def test_deleted_and_day_old_clips_are_dropped():
    old = pa.save_clip(b"1")
    pending = deque([(old, time.time() - 90000), (pa.CLIPS_DIR / "clip_gone.png", time.time())])
    link = FakeLink(bad=[old])
    assert [pa.send_newest(link, pending) for _ in range(2)] == [True, True]
    assert not pending


def test_a_dead_link_raises_and_is_dropped(monkeypatch):
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: real(["cmd", "/c", "echo no route 1>&2& exit 1"], **kw))
    link = pa.MirrorLink("box:Pictures/Clips/")
    with pytest.raises(ConnectionError, match="no route"):
        link.connect()
    assert not link.alive()
