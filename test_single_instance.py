"""Non-disruptive single-instance tests for paste_anywhere.py."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import paste_anywhere as pa  # noqa: E402


def test_named_mutex_blocks_second_instance(tmp_path):
    name = f"Local\\PasteAnywhereTest_{uuid.uuid4().hex}"
    pid_file = tmp_path / "bridge.pid"

    h1 = pa.acquire_single_instance(mutex_name=name, pid_file=pid_file)
    assert h1 is not None
    assert pid_file.read_text(encoding="utf-8").strip() == str(os.getpid())

    try:
        # Second acquisition on the same named mutex must be rejected immediately.
        h2 = pa.acquire_single_instance(mutex_name=name, pid_file=pid_file)
        assert h2 is None
    finally:
        pa.release_single_instance(h1, pid_file=pid_file)

    assert not pid_file.exists()

    # Once released, a new acquisition succeeds cleanly.
    h3 = pa.acquire_single_instance(mutex_name=name, pid_file=pid_file)
    assert h3 is not None
    pa.release_single_instance(h3, pid_file=pid_file)


def test_duplicate_launch_exits_zero_when_live_mutex_held():
    """If the production instance holds Global\\PasteAnywhereMutex, a second launch exits 0 immediately."""
    import status as pa_status

    if not pa_status.is_running():
        return
    proc = subprocess.run(
        [sys.executable, str(ROOT / "paste_anywhere.py")],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0
