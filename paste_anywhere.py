import ctypes
import ctypes.wintypes as wintypes
import hashlib
import io
import os
import queue
import struct
import subprocess
import threading
import time
import traceback
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path

import win32clipboard
import win32con
import win32gui
from PIL import BmpImagePlugin, Image

MUTEX_NAME = "Global\\PasteAnywhereMutex"
ERROR_ALREADY_EXISTS = 183
MARKER_FORMAT_NAME = "PasteAnywhereMarker"
MARKER_DATA = b"present"
CLIPS_DIR = Path(os.environ.get("PASTE_ANYWHERE_DIR", str(Path.home() / "Pictures" / "Clips")))
STATE_DIR = Path(__file__).parent / "state"
LOG_FILE = STATE_DIR / "bridge.log"
PID_FILE = STATE_DIR / "bridge.pid"
LOG_MAX_BYTES = 512 * 1024
LOG_KEEP_LINES = 100

MAX_EDGE_DEFAULT = 2576
MAX_AGE_DAYS_DEFAULT = 30
MAX_TOTAL_MB_DEFAULT = 2048

MIRROR_DEST = os.environ.get("PASTE_ANYWHERE_MIRROR", "")
MIRROR_TIMEOUT_SECONDS = 30
MIRROR_MIN_BYTES_PER_SECOND = 20_000
MIRROR_CHECK_SECONDS = 60
MIRROR_GIVE_UP_SECONDS = 86400

BATCH_KEY = os.environ.get("PASTE_ANYWHERE_BATCH_KEY", "win+shift+a")
BATCH_GAP_SECONDS = 120
BATCH_HOTKEY_ID = 1

WM_HOTKEY = 0x0312
WM_CLIPBOARDUPDATE = 0x031D

marker_format_id = None

TRIM_INTERVAL_SECONDS = 3600
_last_trim_time = 0.0
_purge_lock = threading.Lock()

# image hash -> file already saved for it
RECENT_CLIP_COUNT = 20
_recent_clips = OrderedDict()

# If another program keeps replacing our clipboard with the bare image, give up
# after this many publishes of one image instead of fighting it forever.
MAX_REPUBLISH = 4
REPUBLISH_WINDOW_SECONDS = 5
_publishes = deque(maxlen=MAX_REPUBLISH)

_mirror_queue = queue.Queue()


def log(msg):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}\n"
    f = open(LOG_FILE, "a", encoding="utf-8")
    f.write(line)
    f.close()


def trim_log_if_needed():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not LOG_FILE.exists():
        return
    if LOG_FILE.stat().st_size <= LOG_MAX_BYTES:
        return
    f = open(LOG_FILE, "r", encoding="utf-8", errors="ignore")
    lines = f.readlines()
    f.close()
    tail = lines[-LOG_KEEP_LINES:]
    f = open(LOG_FILE, "w", encoding="utf-8")
    f.writelines(tail)
    f.close()


def get_max_age_days():
    try:
        return float(os.environ.get("PASTE_ANYWHERE_MAX_AGE_DAYS", str(MAX_AGE_DAYS_DEFAULT)))
    except ValueError:
        return float(MAX_AGE_DAYS_DEFAULT)


def get_max_total_mb():
    try:
        return float(os.environ.get("PASTE_ANYWHERE_MAX_TOTAL_MB", str(MAX_TOTAL_MB_DEFAULT)))
    except ValueError:
        return float(MAX_TOTAL_MB_DEFAULT)


def get_max_edge():
    try:
        return int(os.environ.get("PASTE_ANYWHERE_MAX_EDGE", str(MAX_EDGE_DEFAULT)))
    except ValueError:
        return MAX_EDGE_DEFAULT


def purge_old_clips():
    if not CLIPS_DIR.exists():
        return
    max_age_days = get_max_age_days()
    max_total_mb = get_max_total_mb()
    now = time.time()

    try:
        files = sorted(CLIPS_DIR.glob("clip_*.png"), key=lambda p: p.stat().st_mtime)
    except OSError as e:
        log(f"purge_old_clips: failed to list clips: {e}")
        return

    if max_age_days > 0:
        age_cutoff = now - max_age_days * 86400
        remaining = []
        for f in files:
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if mtime < age_cutoff:
                try:
                    f.unlink()
                    log(f"purge_old_clips: removed {f.name} (age cap)")
                except OSError as e:
                    log(f"purge_old_clips: failed to remove {f.name}: {e}")
            else:
                remaining.append(f)
        files = remaining

    if max_total_mb > 0:
        max_total_bytes = max_total_mb * 1024 * 1024
        sized = []
        total = 0
        for f in files:
            try:
                sz = f.stat().st_size
            except OSError:
                continue
            sized.append((f, sz))
            total += sz

        i = 0
        while total > max_total_bytes and i < len(sized):
            f, sz = sized[i]
            try:
                f.unlink()
                total -= sz
                log(f"purge_old_clips: removed {f.name} (size cap)")
            except OSError as e:
                log(f"purge_old_clips: failed to remove {f.name}: {e}")
            i += 1


def _purge_old_clips_worker():
    if not _purge_lock.acquire(blocking=False):
        return
    try:
        purge_old_clips()
    finally:
        _purge_lock.release()


def maybe_trim_log():
    global _last_trim_time
    now = time.time()
    if now - _last_trim_time < TRIM_INTERVAL_SECONDS:
        return
    trim_log_if_needed()
    threading.Thread(target=_purge_old_clips_worker, daemon=True).start()
    _last_trim_time = now


def next_clip_path():
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = CLIPS_DIR / f"clip_{stamp}.png"
    if not base.exists():
        return base
    n = 2
    while True:
        candidate = CLIPS_DIR / f"clip_{stamp}_{n}.png"
        if not candidate.exists():
            return candidate
        n += 1


def encode_png(img):
    # Level 2 is up to 15x faster than optimize=True for a slightly larger file.
    # Encoding is most of the wait between the snip and a working paste.
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=2)
    return buf.getvalue()


def maybe_downscale(img):
    max_edge = get_max_edge()
    if max_edge <= 0:
        return img
    w, h = img.size
    if w <= max_edge and h <= max_edge:
        return img
    scale = max_edge / float(max(w, h))
    new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    return img.resize(new_size, Image.HAMMING)


def build_hdrop(paths):
    header = struct.pack("Iiiii", 20, 0, 0, 0, 1)
    return header + ("\0".join(str(p) for p in paths) + "\0\0").encode("utf-16-le")


class MirrorLink:
    """One sftp session kept open, because connecting costs seconds and a copy does not."""

    def __init__(self, dest):
        self.host, _, folder = dest.partition(":")
        self.folder = folder.rstrip("/") or "."
        self.proc = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def _run(self, commands, size=0):
        """Run sftp commands and return once the last one has finished.

        Windows sftp holds its stdout back until it exits, but not its stderr. So the
        batch ends with a delete of a name that cannot exist, and the error naming it
        is the receipt. sftp -b exits on the first failed command, so a failure shows
        up as end of output instead.
        """
        # CREATE_NO_WINDOW: the bridge runs under pythonw with no console, so a
        # console child would otherwise pop a visible window.
        if not self.alive():
            self.close()
            self.proc = subprocess.Popen(
                ["sftp", "-b", "-", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                 "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", self.host],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        receipt = f"paste-anywhere-receipt-{time.monotonic_ns()}"
        watchdog = threading.Timer(MIRROR_TIMEOUT_SECONDS + size / MIRROR_MIN_BYTES_PER_SECOND, self.proc.kill)
        watchdog.start()
        said = deque(maxlen=3)
        try:
            self.proc.stdin.write("".join(c + "\n" for c in [*commands, f"-rm {receipt}"]))
            self.proc.stdin.flush()
            for line in self.proc.stderr:
                if receipt in line:
                    return
                if line.strip():
                    said.append(line.strip())
        except OSError as e:
            said.append(str(e))
        finally:
            watchdog.cancel()
        self.close()
        raise ConnectionError(" / ".join(said) or "the connection closed or timed out")

    def connect(self):
        self._run([])

    def copy(self, path):
        # Copy to a temporary name, then rename, so an agent never opens half a file.
        final = f"{self.folder}/{path.name}"
        self._run(
            [f'put "{path.as_posix()}" "{final}.part"', f'-rm "{final}"', f'rename "{final}.part" "{final}"'],
            path.stat().st_size,
        )


def send_newest(link, pending):
    """Copy the newest waiting clip. On failure it goes behind the others, so one
    clip that cannot be copied does not hold up the rest. Returns True, or the error text.

    `pending` holds (path, time queued), newest last.
    """
    path, queued = pending.pop()
    start = time.perf_counter()
    try:
        link.copy(path)
    except OSError as e:
        if not path.exists():
            return True
        if time.time() - queued > MIRROR_GIVE_UP_SECONDS:
            log(f"mirror: failed to copy {path.name} for a day, gave up: {e}")
            return True
        pending.appendleft((path, queued))
        return str(e)
    log(f"mirror: copied {path.name} to {MIRROR_DEST} ({elapsed_ms(start)} ms)")
    return True


def mirror_worker():
    link = MirrorLink(MIRROR_DEST)
    pending = deque()
    delay = 0
    while True:
        if not pending and not link.alive():
            try:
                link.connect()
            except OSError:
                pass  # offline; reported below if a clip has to wait
        try:
            pending.append((_mirror_queue.get(timeout=delay if pending else MIRROR_CHECK_SECONDS), time.time()))
        except queue.Empty:
            if not pending:
                continue
        result = send_newest(link, pending)
        if result is True:
            delay = 0
            continue
        if delay == 0:
            log(f"mirror: failed to copy to {MIRROR_DEST}, will keep trying: {result}")
        delay = min(60, max(5, delay * 2))


def elapsed_ms(start):
    return round((time.perf_counter() - start) * 1000)


def open_clipboard_with_retry(hwnd=None, attempts=100, delay=0.01):
    for i in range(attempts):
        try:
            win32clipboard.OpenClipboard(hwnd)
            return True
        except Exception:
            time.sleep(delay)
    return False


def has_format(fmt):
    if isinstance(fmt, str):
        fmt = win32clipboard.RegisterClipboardFormat(fmt)
    return bool(win32clipboard.IsClipboardFormatAvailable(fmt))


# Text or a file: not a screenshot. The named ones are Office objects, which would
# lose their editable form, and the flags a password manager sets to be left alone.
BLOCKERS = (
    win32con.CF_UNICODETEXT,
    win32con.CF_TEXT,
    win32con.CF_HDROP,
    "Rich Text Format",
    "Object Descriptor",
    "Embed Source",
    "Art::GVML ClipFormat",
    "ExcludeClipboardContentFromMonitorProcessing",
    "Clipboard Viewer Ignore",
)


def read_image_clip():
    """Read the clipboard's image formats, or None if this is not a pure image copy.

    The clipboard must be open. "HTML Format" is allowed: a browser's Copy Image
    sets it next to the picture, with no text.
    """
    if has_format(marker_format_id) or any(has_format(f) for f in BLOCKERS):
        return None
    if not (has_format(win32con.CF_DIB) or has_format(win32con.CF_BITMAP)):
        return None
    clip = {win32con.CF_DIB: win32clipboard.GetClipboardData(win32con.CF_DIB)}
    for name in ("PNG", "HTML Format"):
        if has_format(name):
            fmt = win32clipboard.RegisterClipboardFormat(name)
            clip[fmt] = win32clipboard.GetClipboardData(fmt)
    return clip


def clip_to_png(clip):
    """PNG bytes for the saved file, no larger than the edge limit."""
    png = clip.get(win32clipboard.RegisterClipboardFormat("PNG"))
    if png:
        img = Image.open(io.BytesIO(png))
    else:
        img = BmpImagePlugin.DibImageFile(io.BytesIO(clip[win32con.CF_DIB]))
    small = maybe_downscale(img)
    if png and small is img:
        return png
    return encode_png(small)


def png_size(png_bytes):
    return Image.open(io.BytesIO(png_bytes)).size


def save_clip(png_bytes):
    path = next_clip_path()
    part = path.with_suffix(".part")
    part.write_bytes(png_bytes)
    part.replace(path)
    return path


def remember_clip(digest, path):
    _recent_clips[digest] = path
    _recent_clips.move_to_end(digest)
    while len(_recent_clips) > RECENT_CLIP_COUNT:
        _recent_clips.popitem(last=False)


def being_fought(digest):
    now = time.monotonic()
    _publishes.append((digest, now))
    return len(_publishes) == MAX_REPUBLISH and all(
        d == digest and now - t < REPUBLISH_WINDOW_SECONDS for d, t in _publishes
    )


def set_clipboard(formats):
    """Replace the clipboard. It must be open."""
    win32clipboard.EmptyClipboard()
    win32clipboard.SetClipboardData(marker_format_id, MARKER_DATA)
    for fmt, data in formats.items():
        win32clipboard.SetClipboardData(fmt, data)


def path_text(paths):
    # Forward slashes: some terminal apps unescape a paste, so C:\Users\ryan...
    # arrives with a line break where \r was. One line: a newline would submit a
    # terminal prompt.
    texts = [p.as_posix() for p in paths]
    if len(texts) == 1:
        return texts[0]
    return " ".join(f'"{t}"' if " " in t else t for t in texts)


def handle_clip(hwnd):
    start = time.perf_counter()
    if not open_clipboard_with_retry(hwnd):
        log("handle_clip: failed to open the clipboard to read it")
        return
    try:
        clip = read_image_clip()
        seq_before = ctypes.windll.user32.GetClipboardSequenceNumber()
    finally:
        win32clipboard.CloseClipboard()
    if clip is None:
        return

    digest = hashlib.sha256(clip[win32con.CF_DIB]).digest()
    path = _recent_clips.get(digest)
    reused = path is not None and path.exists()
    if reused:
        os.utime(path)
        file_png = path.read_bytes()
    else:
        file_png = clip_to_png(clip)
        path = save_clip(file_png)
        if MIRROR_DEST:
            _mirror_queue.put(path)
    remember_clip(digest, path)

    # Apps that take an image get the original pixels. Only the file is downscaled.
    formats = dict(clip)
    if png_size(file_png) == BmpImagePlugin.DibImageFile(io.BytesIO(clip[win32con.CF_DIB])).size:
        formats.setdefault(win32clipboard.RegisterClipboardFormat("PNG"), file_png)
    formats[win32con.CF_HDROP] = build_hdrop([path])
    formats[win32con.CF_UNICODETEXT] = path_text([path])

    if being_fought(digest):
        log(f"handle_clip: another program keeps replacing the clipboard, left it alone for {path.name}")
        return
    if not open_clipboard_with_retry(hwnd):
        log(f"handle_clip: failed to open the clipboard to publish {path.name}")
        return
    try:
        if ctypes.windll.user32.GetClipboardSequenceNumber() != seq_before:
            log(f"handle_clip: clipboard changed meanwhile, kept {path.name}")
            return
        set_clipboard(formats)
    finally:
        win32clipboard.CloseClipboard()
    how = "re-used" if reused else "saved"
    log(f"handle_clip: {how} and re-set clipboard for {path} ({elapsed_ms(start)} ms)")
    maybe_trim_log()


def last_batch(clips, gap=BATCH_GAP_SECONDS):
    """The newest run of clips taken less than `gap` seconds apart, oldest first.

    `clips` is a list of (mtime, path).
    """
    batch = []
    for mtime, path in sorted(clips, reverse=True):
        if batch and batch[-1][0] - mtime > gap:
            break
        batch.append((mtime, path))
    return [path for _, path in reversed(batch)]


def handle_batch_key(hwnd):
    paths = last_batch([(p.stat().st_mtime, p) for p in CLIPS_DIR.glob("clip_*.png")])
    if not paths:
        log("batch: no clips yet")
        return
    if not open_clipboard_with_retry(hwnd):
        log("batch: failed to open the clipboard")
        return
    try:
        set_clipboard({win32con.CF_HDROP: build_hdrop(paths), win32con.CF_UNICODETEXT: path_text(paths)})
    finally:
        win32clipboard.CloseClipboard()
    log(f"batch: {len(paths)} clips on the clipboard")


def parse_hotkey(text):
    """'win+shift+a' -> (modifiers, virtual key code)"""
    mods = {"alt": 1, "ctrl": 2, "shift": 4, "win": 8}
    *names, key = text.lower().split("+")
    if len(key) != 1 or not key.isalnum() or not names:
        raise ValueError(f"bad hotkey {text!r}, expected something like win+shift+a")
    return sum(mods[n] for n in set(names)), ord(key.upper())


def register_batch_key(hwnd):
    if not BATCH_KEY:
        return
    try:
        mods, key = parse_hotkey(BATCH_KEY)
    except (ValueError, KeyError) as e:
        log(f"main: failed to read PASTE_ANYWHERE_BATCH_KEY: {e}")
        return
    if not ctypes.windll.user32.RegisterHotKey(hwnd, BATCH_HOTKEY_ID, mods | 0x4000, key):
        log(f"main: failed to register {BATCH_KEY}, another program uses it")
        return
    log(f"main: {BATCH_KEY} collects the last run of clips")


def wndproc(hwnd, msg, wparam, lparam):
    if msg in (WM_CLIPBOARDUPDATE, WM_HOTKEY):
        try:
            if msg == WM_HOTKEY:
                handle_batch_key(hwnd)
            else:
                handle_clip(hwnd)
        except Exception:
            log(f"wndproc: unhandled error: {traceback.format_exc()}")
        return 0
    if msg == win32con.WM_DESTROY:
        win32gui.PostQuitMessage(0)
        return 0
    return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


def create_message_window():
    wc = win32gui.WNDCLASS()
    wc.lpfnWndProc = wndproc
    wc.lpszClassName = "PasteAnywhereWindowClass"
    wc.hInstance = win32gui.GetModuleHandle(None)
    class_atom = win32gui.RegisterClass(wc)
    hwnd = win32gui.CreateWindow(
        class_atom,
        "PasteAnywhere",
        0,
        0,
        0,
        0,
        0,
        win32con.HWND_MESSAGE,
        0,
        wc.hInstance,
        None,
    )
    return hwnd


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def acquire_single_instance(mutex_name=MUTEX_NAME, pid_file=PID_FILE):
    """Acquire a Windows named mutex and record the active PID.

    Returns the mutex handle if this process is the sole owner, or None if another
    instance already holds the mutex (or mutex creation failed).
    """
    k32 = _kernel32()
    handle = k32.CreateMutexW(None, False, mutex_name)
    last_error = ctypes.get_last_error()
    if not handle:
        log(f"acquire_single_instance: CreateMutexW failed (err={last_error})")
        return None
    if last_error == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return None
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as e:
        log(f"acquire_single_instance: failed to write pid file: {e}")
    return handle


def release_single_instance(handle, pid_file=PID_FILE):
    if handle:
        try:
            _kernel32().CloseHandle(handle)
        except Exception:
            pass
    try:
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink(missing_ok=True)
    except OSError:
        pass


def main():
    global marker_format_id

    mutex = acquire_single_instance()
    if not mutex:
        return

    try:
        trim_log_if_needed()
        CLIPS_DIR.mkdir(parents=True, exist_ok=True)
        marker_format_id = win32clipboard.RegisterClipboardFormat(MARKER_FORMAT_NAME)

        hwnd = create_message_window()
        ok = ctypes.windll.user32.AddClipboardFormatListener(hwnd)
        if not ok:
            log("main: AddClipboardFormatListener failed")
            return

        log("main: paste-anywhere started")
        register_batch_key(hwnd)
        if MIRROR_DEST:
            log(f"main: mirroring clips to {MIRROR_DEST}")
            threading.Thread(target=mirror_worker, daemon=True).start()
        win32gui.PumpMessages()
    except Exception:
        log(f"main: unhandled exception, exiting:\n{traceback.format_exc()}")
    finally:
        release_single_instance(mutex)


if __name__ == "__main__":
    main()
