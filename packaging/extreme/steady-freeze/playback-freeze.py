#!/usr/bin/python3
"""Own a bounded, disconnect-safe freezer lease for the idle tty1 getty."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import pwd
import select
import signal
import socket
import struct
import sys
import time


SOCKET = Path("/run/nuc-ram-daily/playback-freeze.sock")
CGROUP = Path("/sys/fs/cgroup/system.slice/system-getty.slice/getty@tty1.service")
CGROUP_NAME = "/system.slice/system-getty.slice/getty@tty1.service"
MARKER = Path("/run/nuc-playback-freeze/owned.json")
PROC = Path("/proc")
SESSIONS = Path("/run/systemd/sessions")
AGETTY = "/usr/sbin/agetty"
TTY = "/dev/tty1"
BOUNDARY_TIMEOUT = 0.75
MAX_COMMAND = 16


class StopRequested(Exception):
    pass


@contextmanager
def target():
    try:
        directory = os.open(CGROUP, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        yield None
        return
    try:
        yield directory
    finally:
        os.close(directory)


def cgroup_file(directory, name, mode="r"):
    return open(name, mode, opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, dir_fd=directory))


def field_map(stream):
    stream.seek(0)
    return dict(line.split(maxsplit=1) for line in stream.read().splitlines() if line.strip())


def request(directory):
    with cgroup_file(directory, "cgroup.freeze") as stream:
        value = stream.read().strip()
    if value not in ("0", "1"):
        raise RuntimeError("Unexpected freezer request state")
    return value


def effective(stream):
    frozen = field_map(stream).get("frozen")
    if frozen not in ("0", "1"):
        raise RuntimeError("cgroup.events has no valid frozen state")
    return frozen


def local_login():
    # A PAM/logind user session can outlive the agetty process in its own scope.
    for session in SESSIONS.iterdir():
        if not session.is_file():
            continue
        try:
            entries = dict(line.partition("=")[::2] for line in session.read_text().splitlines() if "=" in line)
        except FileNotFoundError:
            continue
        tty = entries.get("TTY", "")
        kind = entries.get("CLASS", "user")
        if tty in {"tty1", TTY} or (kind.startswith("user") and entries.get("REMOTE") != "1"):
            return True
    return False


def getty_identity(directory):
    with cgroup_file(directory, "cgroup.stat") as stat:
        if field_map(stat).get("nr_descendants") != "0":
            return None
    with cgroup_file(directory, "cgroup.procs") as members:
        processes = members.read().split()
    if len(processes) != 1 or not processes[0].isdigit() or local_login():
        return None
    process = PROC / processes[0]
    try:
        if (
            os.readlink(process / "exe") != AGETTY
            or os.readlink(process / "fd/0") != TTY
            or "0::" + CGROUP_NAME not in (process / "cgroup").read_text().splitlines()
        ):
            return None
        start = (process / "stat").read_text().rpartition(") ")[2].split()[19]
    except (FileNotFoundError, ProcessLookupError):
        return None
    return int(processes[0]), start


def identity(directory):
    metadata = os.fstat(directory)
    return {"device": metadata.st_dev, "inode": metadata.st_ino}


def save_marker(directory):
    if MARKER.exists():
        raise RuntimeError("A prior owned freeze still needs cleanup")
    temporary = MARKER.with_suffix(".tmp")
    try:
        with temporary.open("x") as stream:
            json.dump(identity(directory), stream)
        temporary.replace(MARKER)
    finally:
        temporary.unlink(missing_ok=True)


def set_frozen(directory, value):
    with cgroup_file(directory, "cgroup.events") as events:
        state = effective(events)
        requested = request(directory)
        if value == "1" and (state != "0" or requested != "0"):
            return False
        if requested != value:
            with cgroup_file(directory, "cgroup.freeze", "w") as stream:
                stream.write(value + "\n")
        poller = select.poll()
        poller.register(events, select.POLLPRI | select.POLLERR)
        deadline = time.monotonic() + BOUNDARY_TIMEOUT
        while effective(events) != value:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"getty freezer did not reach frozen={value}")
            poller.poll(max(1, int(remaining * 1000)))
    return True


def thaw():
    try:
        owned = json.loads(MARKER.read_text())
    except FileNotFoundError:
        MARKER.with_suffix(".tmp").unlink(missing_ok=True)
        return
    with target() as directory:
        if directory is None or identity(directory) != owned:
            # The original cgroup no longer exists. Never thaw a replacement.
            MARKER.unlink()
            return
        try:
            set_frozen(directory, "0")
        finally:
            # If an ancestor was subsequently frozen, our request is still released.
            if request(directory) == "0":
                MARKER.unlink()


def enter():
    with target() as directory:
        if directory is None:
            return
        try:
            getty = getty_identity(directory)
        except FileNotFoundError:
            return
        if getty is None:
            return
        with cgroup_file(directory, "cgroup.events") as events:
            if request(directory) != "0" or effective(events) != "0":
                return
        save_marker(directory)
        try:
            if not set_frozen(directory, "1"):
                MARKER.unlink()
                return
            if getty_identity(directory) != getty:
                thaw()
        except BaseException:
            thaw()
            raise


def reply(connection, data):
    connection.settimeout(BOUNDARY_TIMEOUT)
    try:
        connection.sendall(data)
    finally:
        connection.settimeout(None)


def lease(connection):
    entered = False
    pending = b""
    try:
        while True:
            incoming = connection.recv(64)
            if not incoming:
                return
            pending += incoming
            while b"\n" in pending:
                command, pending = pending.split(b"\n", 1)
                if command == b"enter":
                    if not entered:
                        enter()
                        entered = True
                elif command == b"leave":
                    thaw()
                    entered = False
                else:
                    reply(connection, b"ERR\n")
                    return
                reply(connection, b"OK\n")
            if len(pending) > MAX_COMMAND:
                reply(connection, b"ERR\n")
                return
    except (BrokenPipeError, ConnectionResetError):
        pass
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Playback freeze lease: {error}", file=sys.stderr, flush=True)
        try:
            reply(connection, b"ERR\n")
        except OSError:
            pass
    finally:
        thaw()


def listener_from_systemd():
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("Expected one socket from systemd")
    listener = socket.socket(fileno=3)
    if (
        listener.family != socket.AF_UNIX
        or listener.type != socket.SOCK_STREAM
        or listener.getsockname() != str(SOCKET)
        or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
    ):
        listener.close()
        raise RuntimeError("Unexpected playback-freeze activation socket")
    return listener


def serve():
    allowed_uid = pwd.getpwnam("srova").pw_uid
    with listener_from_systemd() as listener:
        thaw()
        while True:
            connection, _address = listener.accept()
            with connection:
                credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                _pid, uid, _gid = struct.unpack("3i", credentials)
                if uid != allowed_uid:
                    try:
                        reply(connection, b"ERR\n")
                    except OSError:
                        pass
                    continue
                lease(connection)


def stop_requested(_signum, _frame):
    raise StopRequested


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"serve", "cleanup"}:
        raise RuntimeError("Usage: playback-freeze.py serve|cleanup")
    os.umask(0o077)
    if sys.argv[1] == "cleanup":
        thaw()
        return
    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    try:
        serve()
    except StopRequested:
        pass
    finally:
        thaw()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Playback freeze service: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
