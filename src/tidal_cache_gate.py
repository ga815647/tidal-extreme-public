"""Open the host music cache only in a stopped RAM playback window."""

from contextlib import contextmanager
import os
import select
import socket


def cache_request(command):
    if command not in ("open", "close"):
        raise ValueError("Unknown music cache command")

    endpoint = os.environ.get("SROVA_RAM_DAILY_CACHE_SOCKET")
    if not endpoint:
        if os.environ.get("SROVA_RAM_DAILY") == "1":
            raise OSError("RAM daily music cache socket is not configured")
        return

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(30)
            connection.connect(endpoint)
            connection.sendall(command.encode("ascii") + b"\n")
            with connection.makefile("rb") as reply:
                message = reply.readline(512)
    except OSError as error:
        raise OSError(f"Unable to {command} the music cache") from error

    if message != b"OK\n":
        reason = message.decode("utf-8", errors="replace").strip()
        raise OSError(f"Unable to {command} the music cache: {reason or 'missing reply'}")


class LibraryUnconfirmed(OSError):
    """The broker may still own a mount or be waiting for eMMC I/O."""


def _library_request(connection, command):
    # A reply queued during SQLite work cannot acknowledge this close.
    unverified = False
    if command == b"close\n":
        try:
            check = select.poll()
            check.register(connection, select.POLLIN)
            unverified = bool(check.poll(0))
        except (OSError, ValueError, OverflowError):
            unverified = True  # Still send close, then require an independent drain.
    try:
        connection.sendall(command)
        message = b""
        while b"\n" not in message and len(message) < 512:
            part = connection.recv(512 - len(message))
            if not part:
                break
            message += part
    except OSError as error:
        raise LibraryUnconfirmed("Library exchange interrupted") from error
    if not unverified and message == b"OK\n":
        return
    if (command == b"library-window\n" and message.startswith(b"ERR ")
            and message.endswith(b"\n") and message.count(b"\n") == 1
            and message != b"ERR PENDING\n"):
        raise OSError("Library window refused")
    raise LibraryUnconfirmed("Library window not acknowledged")


@contextmanager
def _library_connection():
    endpoint = os.environ.get("SROVA_RAM_DAILY_CACHE_SOCKET")
    if not endpoint:
        raise OSError("RAM daily music cache socket is not configured")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        # RuntimeMaxSec=45 includes teardown after the 30-second command deadline.
        connection.settimeout(50)
        connection.connect(endpoint)
        yield connection


def library_drain():
    """A fresh lock acquisition can confirm idle storage, never the transaction."""
    with _library_connection() as connection:
        _library_request(connection, b"library-drain\n")


@contextmanager
def library_window():
    """One accepted connection owns the device through the final drain."""
    with _library_connection() as connection:
        _library_request(connection, b"library-window\n")
        try:
            yield
        finally:
            _library_request(connection, b"close\n")
