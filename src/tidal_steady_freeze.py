"""Hold an opt-in host freeze lease while prepared audio is playing."""

import logging
import socket
import threading
import time


LOG = logging.getLogger(__name__)


class SteadyPlaybackFreeze:
    """Send phase changes to a supervisor that thaws when the lease socket closes."""

    def __init__(self, endpoint, *, timeout=.20):
        self._endpoint = endpoint
        self._timeout = timeout
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._ticket = 0
        self._generation = None
        self._pending = False
        self._requested = False
        self._closed = False
        self._connection = None
        self._worker = threading.Thread(target=self._serve, name="srova-steady-freeze", daemon=True)
        self._worker.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def transition(self, generation=None):
        """Release an old lease before a native transition and return a fresh ticket."""
        with self._lock:
            return self._transition_locked(generation)

    def _transition_locked(self, generation):
        self._ticket += 1
        self._generation = generation
        self._pending = self._requested = False
        connection, self._connection = self._connection, None
        if connection is not None:
            with connection:
                try:
                    self._request(connection, b"leave\n", time.monotonic() + self._timeout)
                except OSError as error:
                    LOG.warning("Host freeze supervisor leave failed: %s", error)
        return self._ticket

    def started(self, ticket):
        """Schedule the handshake without delaying the confirmed native Play."""
        with self._lock:
            if self._closed or ticket != self._ticket or self._generation is None or self._requested:
                return False
            self._pending = self._requested = True
            self._wake.set()
            return True

    def ended(self, generation):
        with self._lock:
            if generation is not None and generation == self._generation:
                self._transition_locked(None)

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._transition_locked(None)
                self._wake.set()
        self._worker.join()

    @staticmethod
    def _request(connection, command, deadline):
        connection.settimeout(max(0., deadline - time.monotonic()))
        connection.sendall(command)
        reply = bytearray()
        while len(reply) < 3:
            connection.settimeout(max(0., deadline - time.monotonic()))
            data = connection.recv(3 - len(reply))
            if not data:
                break
            reply.extend(data)
        if reply != b"OK\n":
            raise OSError("expected an OK reply")

    def _serve(self):
        while True:
            self._wake.wait()
            with self._lock:
                self._wake.clear()
                if self._closed:
                    return
                if self._pending:
                    self._pending = False
                    self._acquire()

    def _acquire(self):
        connection = None
        try:
            deadline = time.monotonic() + self._timeout
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(self._timeout)
            connection.connect(self._endpoint)
            self._request(connection, b"enter\n", deadline)
            self._connection = connection
        except OSError as error:
            if connection is not None:
                connection.close()
            LOG.warning("Host freeze supervisor enter failed: %s", error)
