"""Event-driven pause window and a one-shot systemd maintenance condition."""

import argparse
import json
import sys
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Lock
from time import monotonic


STATUS_PATH = "/status?maintenance_pause=1"
THRESHOLD_SECONDS = 600


class PauseWindow:
    def __init__(self, clock=monotonic):
        self._clock = clock
        self._lock = Lock()
        self._track_id = None
        self._since = None
        self._generation = 0

    def generation(self):
        with self._lock:
            return self._generation

    def pause(self, track_id, *, generation=None):
        if not track_id:
            return
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            if track_id != self._track_id or self._since is None:
                self._track_id = track_id
                self._since = self._clock()

    def clear(self):
        with self._lock:
            self._generation += 1
            self._track_id = None
            self._since = None

    def snapshot(self, track_id, *, paused, preparing):
        with self._lock:
            elapsed = None
            if paused and not preparing and track_id == self._track_id and self._since is not None:
                elapsed = max(0.0, self._clock() - self._since)
        return {
            "eligible": elapsed is not None and elapsed >= THRESHOLD_SECONDS,
            "paused_seconds": elapsed,
            "threshold_seconds": THRESHOLD_SECONDS,
        }


def local_status_request(peer, headers, port):
    return (peer[0] == "127.0.0.1"
            and headers.get("Host") == f"127.0.0.1:{port}"
            and not any(headers.get(name) for name in ("Forwarded", "X-Forwarded-For", "X-Real-IP")))


def read_eligible(port):
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
        connection.request("GET", STATUS_PATH, headers={"Host": f"127.0.0.1:{port}"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"player status returned HTTP {response.status}")
        payload = json.loads(response.read(4096))
    pause = payload.get("maintenance_pause") if isinstance(payload, dict) else None
    if not isinstance(pause, dict) or pause.get("threshold_seconds") != THRESHOLD_SECONDS:
        raise ValueError("player has no compatible maintenance status")
    elapsed = pause.get("paused_seconds")
    return pause.get("eligible") is True and type(elapsed) in (int, float) and elapsed >= THRESHOLD_SECONDS


def mark_pending(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.touch(exist_ok=False)
    except FileExistsError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=8081, type=int, help="local TIDAL Extreme HTTP port")
    parser.add_argument("--pending-file", required=True, type=Path, help="persistent marker for this maintenance job")
    parser.add_argument("--complete", action="store_true", help="clear the marker after successful maintenance")
    args = parser.parse_args(argv)

    try:
        if args.complete:
            args.pending_file.unlink(missing_ok=True)
            return 0
        try:
            eligible = read_eligible(args.port)
        except (OSError, ValueError, HTTPException) as error:
            print(f"Maintenance deferred: {error}", file=sys.stderr)
            eligible = False
        if eligible:
            if args.pending_file.exists():
                print("Maintenance can run after the earlier deferral.")
            return 0
        mark_pending(args.pending_file)
        print("Maintenance remains pending until a scheduled check finds a ten-minute pause.")
        return 1
    except OSError as error:
        print(f"Could not update the maintenance marker: {error}", file=sys.stderr)
        return 255


if __name__ == "__main__":
    sys.exit(main())
