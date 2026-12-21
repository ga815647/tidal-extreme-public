"""Handle one authenticated cache or login request on an accepted systemd socket."""

import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host import CONFIG, DISK, HOME, RUN, USER, output, require  # noqa: E402

PRIVATE = RUN / "private"
BACK = PRIVATE / "backing"
AUDIO = RUN / "audio"
TOKEN = "hiresti_token.json"


def mounted(path):
    return path.is_mount()


def run(*args):
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def close(inflight, timeout=3):
    if mounted(BACK):
        run("sync", "-f", BACK)
    if mounted(AUDIO):
        run("umount", AUDIO)
    if mounted(BACK):
        run("umount", BACK)
    require(not mounted(AUDIO) and not mounted(BACK), "Storage still mounted")
    deadline = time.monotonic() + timeout
    while True:
        reads, writes = map(int, inflight.read_text().split())
        if reads == writes == 0:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Disk still active")
        time.sleep(.01)


def directory(path, uid):
    st = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISDIR(st.st_mode)
            and st.st_uid == uid and not st.st_mode & 0o022, "Unexpected storage directory")


def account(command, state, store, uid):
    directory(state, uid)
    require(not os.path.lexists(state / "hiresti_token.pkl"), "Legacy token present")
    source, target = state / TOKEN, store / TOKEN
    if command == "logout":
        require(not os.path.lexists(source), "Unconfirmed logout")
        target.unlink(missing_ok=True)
    elif command == "login":
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_uid == uid and st.st_nlink == 1
                    and not st.st_mode & 0o077 and 0 < st.st_size <= 65536, "Invalid credential file")
            data = stream.read(65537)
            require(len(data) == st.st_size and isinstance(json.loads(data), dict), "Invalid login")
        fd, name = tempfile.mkstemp(dir=store)
        try:
            with os.fdopen(fd, "wb") as temp:
                temp.write(data)
                temp.flush()
                os.fsync(fd)
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
    else:
        raise ValueError("Unknown command")
    fd = os.open(store, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def window(command, config, uid):
    inflight = Path("/sys/class/block") / config["disk"] / "inflight"
    if command == "close":
        close(inflight)
        return
    require(not mounted(AUDIO) and not mounted(BACK), "Storage busy")
    device = (Path("/dev/disk/by-uuid") / config["uuid"]).resolve(strict=True)
    require(device.is_block_device() and str(device) == config["device"]
            and output("lsblk", "-nro", "PKNAME", device) == config["disk"], "Root disk changed")
    BACK.mkdir(mode=0o700, exist_ok=True)
    directory(BACK, 0)
    store = BACK / DISK.relative_to("/")
    try:
        run("mount", "-t", "ext4", "-o", "rw,noatime,nosuid,nodev,noexec", device, BACK)
        require(mounted(BACK) and output("findmnt", "-nro", "UUID", "-M", BACK) == config["uuid"],
                "Wrong backing mount")
        directory(store, 0)
        if command == "open":
            directory(store / "cache", uid)
            AUDIO.mkdir(mode=0o555, exist_ok=True)
            directory(AUDIO, 0)
            run("mount", "--bind", store / "cache", AUDIO)
            require(mounted(AUDIO) and AUDIO.samefile(store / "cache"), "Unverified cache mount")
            return
        account(command, HOME / ".config/hiresti", store, uid)
    except BaseException:
        close(inflight)
        raise
    close(inflight)


def dispatch(channel, request, pid, uid, main_pid, player_uid, perform):
    require(pid > 1 and pid == main_pid and uid == player_uid, "Not the main player")
    valid = {"account": (b"login\n", b"logout\n"), "cache": (b"open\n", b"close\n")}
    require(request in valid[channel], "Invalid request")
    perform(request[:-1].decode("ascii"))
    return b"OK\n" if channel == "cache" else b"ok\n"


def serve(channel, peer=None):
    import fcntl
    import pwd
    require(os.geteuid() == 0 and output("findmnt", "-nro", "FSTYPE", "-M", "/") == "tmpfs",
            "RAM host required")
    config = json.loads(CONFIG.read_text())
    uid = pwd.getpwnam(USER).pw_uid
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    directory(PRIVATE, 0)
    with (PRIVATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if peer is None:
            return window("close", config, uid)
        pid, peer_uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        peer.settimeout(2)
        request = b""
        while b"\n" not in request and len(request) < 16:
            part = peer.recv(16 - len(request))
            if not part:
                break
            request += part
        main_pid = int(output("systemctl", "show", "-P", "MainPID", "tidal-extreme.service"))
        peer.sendall(dispatch(channel, request, pid, peer_uid, main_pid, uid,
                              lambda command: window(command, config, uid)))


if __name__ == "__main__":
    if sys.argv[1:] == ["close"]:
        serve("close")
    else:
        with socket.socket(fileno=0) as connection:
            try:
                serve(sys.argv[1], connection)
            except Exception:
                connection.sendall(b"ERR\n")
                raise SystemExit(1)
