"""Wait briefly for a planned RAM download before starting prepared audio."""

from threading import Event
import os


def record_phase(phase, track_id):
    """Write a marker to the RAM-backed trace instance during explicit tests."""
    if os.environ.get("SROVA_RAM_DAILY_TRACE") != "1":
        return
    marker = os.environ.get("SROVA_RAM_DAILY_TRACE_MARKER",
                            "/sys/kernel/tracing/instances/srova-quiet/trace_marker")
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.write(fd, f"srova_quiet phase={phase} track={track_id}\n".encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def start_after_warm_download(activate, finish, *, idle_add, timeout_add, source_remove,
                              settle_ms=120, limit_ms=1600, wait_for_data=True):
    """Activate on the main loop; let a download worker report its first bytes."""
    if not wait_for_data:
        # Even catalog work can rotate the token needed by the selected PCM.
        # The caller checks the committed transport before waking its worker.
        finish()
        activate(lambda: None)
        return

    finished = Event()
    deadline_source = None
    settle_source = None

    def finish_once():
        if finished.is_set():
            return
        finished.set()
        for source in (deadline_source, settle_source):
            if source is not None:
                source_remove(source)
        finish()

    def deadline_reached():
        nonlocal deadline_source
        deadline_source = None
        finish_once()
        return False

    def settled():
        nonlocal settle_source
        settle_source = None
        finish_once()
        return False

    def warm_on_main_loop():
        nonlocal settle_source
        if not finished.is_set() and settle_source is None:
            settle_source = timeout_add(settle_ms, settled)
        return False

    def on_first_data():
        if not finished.is_set():
            idle_add(warm_on_main_loop)

    if activate(on_first_data):
        deadline_source = timeout_add(limit_ms, deadline_reached)
    else:
        finish_once()
