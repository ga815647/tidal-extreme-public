"""Versioned playback invalidations for the headless browser control plane."""

from collections import deque
from dataclasses import dataclass
from socket import SHUT_WR, socketpair
from threading import Lock
from uuid import uuid4


@dataclass(frozen=True)
class PlaybackStatusCursor:
    epoch: str
    seq: int
    seek_revision: int

    def message(self, kind, **fields):
        return {"epoch": self.epoch, "seq": self.seq, "kind": kind, **fields}

    def headers(self):
        return {
            "X-Srova-Playback-Epoch": self.epoch,
            "X-Srova-Playback-Revision": str(self.seq),
            "X-Srova-Playback-Seek-Revision": str(self.seek_revision),
        }


class _PlaybackStatusInbox:
    """A bounded invalidation queue with one readiness byte while nonempty."""

    def __init__(self):
        self.reader, self._writer = socketpair()
        self.reader.setblocking(False)
        self._writer.setblocking(False)
        self._lock = Lock()
        self._frames = deque(maxlen=8)

    def push(self, frame):
        with self._lock:
            if not self._frames:
                self._writer.send(b"!")
            self._frames.append(frame)

    def pop(self):
        with self._lock:
            if not self._frames:
                return None
            frame = self._frames.popleft()
            if not self._frames:
                self.reader.recv(1)
            return frame

    def close(self):
        with self._lock:
            self._frames.clear()
            try:
                self._writer.shutdown(SHUT_WR)
            except OSError:
                pass
            self._writer.close()
            self.reader.close()


class PlaybackStatusEvents:
    def __init__(self, max_subscribers=16):
        self._max_subscribers = max_subscribers
        self._subscribers = {}
        self._next_subscription = 1
        self._lock = Lock()
        self._cursor = PlaybackStatusCursor(uuid4().hex, 0, 0)

    def sample(self):
        with self._lock:
            return self._cursor

    def has_subscribers(self):
        with self._lock:
            return bool(self._subscribers)

    def publish(self, reason, *, seek=False, **fields):
        with self._lock:
            seq = self._cursor.seq + 1
            self._cursor = PlaybackStatusCursor(
                self._cursor.epoch, seq, seq if seek else self._cursor.seek_revision,
            )
            if self._subscribers:
                if "playback" in fields or "queue_reorder" in fields:
                    fields["seek_revision"] = self._cursor.seek_revision
                frame = self._cursor.message("change", reason=reason, **fields)
                for subscription, inbox in tuple(self._subscribers.items()):
                    try:
                        inbox.push(frame)
                    except OSError:
                        self._subscribers.pop(subscription)
                        inbox.close()
            return self._cursor

    def subscribe(self):
        with self._lock:
            if len(self._subscribers) >= self._max_subscribers:
                return None
            try:
                inbox = _PlaybackStatusInbox()
            except OSError:
                return None
            subscription = self._next_subscription
            self._next_subscription += 1
            self._subscribers[subscription] = inbox
            ready = self._cursor.message("ready", delivery="events-only")
            return subscription, inbox, ready

    def unsubscribe(self, subscription):
        with self._lock:
            inbox = self._subscribers.pop(subscription, None)
        if inbox is not None:
            inbox.close()
