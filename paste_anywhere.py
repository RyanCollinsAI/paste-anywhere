import ctypes
import ctypes.wintypes as wintypes
import hashlib
import io
import os
import struct
import subprocess
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

import win32clipboard
import win32con
import win32gui
from PIL import Image, ImageGrab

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

MAX_EDGE_DEFAULT = 1568
MAX_AGE_DAYS_DEFAULT = 30
MAX_TOTAL_MB_DEFAULT = 2048

MIRROR_DEST = os.environ.get("PASTE_ANYWHERE_MIRROR", "")
MIRROR_TIMEOUT_SECONDS = 30

marker_format_id = None

TRIM_INTERVAL_SECONDS = 3600
_last_trim_time = 0.0
_purge_lock = threading.Lock()

RECENT_HASH_COUNT = 5
_recent_hashes = deque(maxlen=RECENT_HASH_COUNT)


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


def image_to_dib(img):
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    return buf.getvalue()[14:]


def maybe_downscale(img):
    max_edge = get_max_edge()
    if max_edge <= 0:
        return img
    w, h = img.size
    if w <= max_edge and h <= max_edge:
        return img
    scale = max_edge / float(max(w, h))
    new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
    return img.resize(new_size, Image.LANCZOS)


def build_hdrop(path_str):
    header = struct.pack("Iiiii", 20, 0, 0, 0, 1)
    files_bytes = (path_str + "\0\0").encode("utf-16-le")
    return header + files_bytes


def mirror_clip(path):
    # CREATE_NO_WINDOW: the bridge runs under pythonw with no console, so a
    # console child like scp would otherwise pop a visible window.
    try:
        result = subprocess.run(
            ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", str(path), MIRROR_DEST],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=MIRROR_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception as e:
        log(f"mirror_clip: failed to copy {path.name} to {MIRROR_DEST}: {e}")
        return
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        log(f"mirror_clip: failed to copy {path.name} to {MIRROR_DEST}: {err}")
        return
    log(f"mirror_clip: copied {path.name} to {MIRROR_DEST}")


def open_clipboard_with_retry(hwnd=None, attempts=10, delay=0.1):
    for i in range(attempts):
        try:
            win32clipboard.OpenClipboard(hwnd)
            return True
        except Exception:
            time.sleep(delay)
    return False


def is_pure_bitmap_clip():
    has_bitmap = win32clipboard.IsClipboardFormatAvailable(
        win32con.CF_DIB
    ) or win32clipboard.IsClipboardFormatAvailable(win32con.CF_BITMAP)
    if not has_bitmap:
        return False
    blockers = [
        win32con.CF_UNICODETEXT,
        win32con.CF_TEXT,
        win32con.CF_HDROP,
    ]
    for fmt in blockers:
        if win32clipboard.IsClipboardFormatAvailable(fmt):
            return False
    for name in ("HTML Format", "Rich Text Format"):
        fmt_id = win32clipboard.RegisterClipboardFormat(name)
        if win32clipboard.IsClipboardFormatAvailable(fmt_id):
            return False
    return True


def handle_clip():
    if not open_clipboard_with_retry():
        log("handle_clip: could not open clipboard to check marker")
        return
    try:
        has_marker = win32clipboard.IsClipboardFormatAvailable(marker_format_id)
        if has_marker:
            return
        if not is_pure_bitmap_clip():
            return
        seq_before = ctypes.windll.user32.GetClipboardSequenceNumber()
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass

    img = ImageGrab.grabclipboard()
    if img is None or isinstance(img, list):
        log("handle_clip: grabclipboard returned None or file list, skipping")
        return

    img = maybe_downscale(img)

    try:
        capture_hash = hashlib.sha256(image_to_dib(img)).digest()
    except Exception as e:
        log(f"handle_clip: failed to hash capture: {e}")
        return

    if capture_hash in _recent_hashes:
        log("handle_clip: duplicate clip, skipped")
        return

    try:
        out_path = next_clip_path()
        img.save(out_path, "PNG", optimize=True)
    except Exception as e:
        log(f"handle_clip: failed to save PNG: {e}")
        return

    verify_ok = False
    verify_err = None
    for attempt in range(3):
        try:
            with Image.open(out_path) as verify_img:
                verify_img.load()
            verify_ok = True
            break
        except Exception as e:
            verify_err = e
            if attempt < 2:
                time.sleep(0.2)
    if not verify_ok:
        log(f"handle_clip: integrity check failed for {out_path}: {verify_err}")
        out_path.unlink(missing_ok=True)
        return

    try:
        png_bytes = out_path.read_bytes()
        dib_bytes = image_to_dib(img)
        path_str = str(out_path)
        # The pasted text uses forward slashes. Some terminal apps unescape a
        # paste, so C:\Users\ryan... arrives with a line break where \r was.
        text_path = out_path.as_posix()
        hdrop_bytes = build_hdrop(path_str)
        png_format_id = win32clipboard.RegisterClipboardFormat("PNG")
    except Exception as e:
        log(f"handle_clip: failed to build clipboard payloads: {e}")
        out_path.unlink(missing_ok=True)
        return

    if not open_clipboard_with_retry():
        log("handle_clip: could not open clipboard to re-set data")
        out_path.unlink(missing_ok=True)
        return

    seq_now = ctypes.windll.user32.GetClipboardSequenceNumber()
    if seq_now != seq_before:
        log(f"handle_clip: clipboard changed during processing, kept {out_path}, skipped clipboard re-set")
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass
        return

    reset_ok = False
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(marker_format_id, MARKER_DATA)
        win32clipboard.SetClipboardData(win32con.CF_DIB, dib_bytes)
        win32clipboard.SetClipboardData(png_format_id, png_bytes)
        win32clipboard.SetClipboardData(win32con.CF_HDROP, hdrop_bytes)
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text_path)
        log(f"handle_clip: saved and re-set clipboard for {out_path}")
        reset_ok = True
    except Exception as e:
        log(f"handle_clip: failed to set clipboard data (possible race): {e}")
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass

    if reset_ok:
        _recent_hashes.append(capture_hash)
        if MIRROR_DEST:
            threading.Thread(target=mirror_clip, args=(out_path,), daemon=True).start()
        maybe_trim_log()
    else:
        out_path.unlink(missing_ok=True)


def wndproc(hwnd, msg, wparam, lparam):
    if msg == 0x031D:
        try:
            handle_clip()
        except Exception as e:
            log(f"wndproc: unhandled error in handle_clip: {e}")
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
        if MIRROR_DEST:
            log(f"main: mirroring clips to {MIRROR_DEST}")
        win32gui.PumpMessages()
    except Exception:
        log(f"main: unhandled exception, exiting:\n{traceback.format_exc()}")
    finally:
        release_single_instance(mutex)


if __name__ == "__main__":
    main()
