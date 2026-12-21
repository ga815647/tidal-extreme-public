"""Client for the optional, host-provisioned USB queue controls."""

import ipaddress
import json
import re
from pathlib import Path
import socket
import stat

_CAP_PARAMETER = Path("/sys/module/snd_usb_audio/parameters/source_pages_urb_cap")
_CMDLINE = Path("/proc/cmdline")
_MODULES = Path("/sys/module")
_BOOT = Path("/run/nuc-ram-daily")
_DAC = Path("/proc/asound/D90SE")
_L3_TRIAL = "nuc_l3_trial=nuc-l3-one-12452d55159b783c"
_L3_IDS = ("73be7d31217355836e63c4ebf5085c8d779acad9", "a2043fb6fc5b79600166035a5445694983c87ac2")
_DAILY_IDS = ("ac11324651ac6f59acd2aabbc01be95a9e46e8e5", "28bf6cf043bff92b3ecfbedfb83a4e3dee2cb297")
_CONTROL_SOCKET = "/run/tidal-extreme-urb/control.sock"
_COMMUNITY_SOCKET = "/run/tidal-extreme-community-urb/control.sock"
ALLOWED_CAPS = (0, 4, 5, 6)
LEGACY_PROFILE_CAPS = {"16x6": 6, "24x4": 4, **{str(cap): cap for cap in ALLOWED_CAPS}}
PROFILE_CAPS = {
    **LEGACY_PROFILE_CAPS,
    **{str(cap): cap for cap in range(1, 7)},
    **{f"std{packets}x{cap}": cap for packets in range(1, 25) for cap in range(1, 7)},
}
COMMUNITY_PROFILE_CAPS = {
    **{str(cap): cap for cap in range(7)},
    **{f"std{packets}x{cap}": cap for packets in range(1, 25) for cap in range(7)},
}
_ERROR_STATUS = {
    "bad_request": 400,
    "invalid_request": 400,
    "conflict": 409,
    "restart_pending": 409,
    "unsupported": 503,
    "operation_failed": 503,
}


def _read_only_status():
    try:
        value = int(_CAP_PARAMETER.read_text(encoding="ascii"))
        active = value if 0 <= value <= 6 else None
    except (OSError, ValueError):
        active = None
    return {
        "supported": False,
        "active_cap": active,
        "pending_cap": None,
        "allowed_caps": [],
        "restart_required": False,
        "restart_pending": False,
    }


def _read_status(payload):
    active = payload.get("active_cap")
    pending = payload.get("pending_cap")
    restart_pending = payload.get("restart_pending", False)
    profiles = {}
    changed = active != pending
    version = payload.get("profile_version")
    if "profile_version" in payload and (type(version) is not int or version != 2):
        raise ValueError("unknown USB profile protocol")
    known = PROFILE_CAPS if version == 2 else LEGACY_PROFILE_CAPS
    if any(key in payload for key in ("allowed_profiles", "active_profile", "pending_profile")):
        allowed = payload.get("allowed_profiles")
        current = payload.get("active_profile")
        saved = payload.get("pending_profile")
        if (not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed)
                or len(allowed) != len(known) or set(allowed) != set(known)
                or current not in allowed or saved not in allowed
                or known[current] != active or known[saved] != pending):
            raise ValueError("invalid USB transfer profiles")
        profiles = {"allowed_profiles": allowed, "active_profile": current, "pending_profile": saved}
        changed = current != saved
        if version == 2:
            profiles["profile_version"] = version
    elif version is not None:
        raise ValueError("missing USB transfer profiles")
    if (payload.get("supported") is not True
            or type(active) is not int or not 0 <= active <= 6
            or type(pending) is not int or pending not in (range(7) if version == 2 else ALLOWED_CAPS)
            or payload.get("allowed_caps") != list(ALLOWED_CAPS)
            or type(payload.get("restart_required")) is not bool
            or payload["restart_required"] != changed
            or type(restart_pending) is not bool):
        raise ValueError("invalid host state")
    return {
        "supported": True,
        "active_cap": active,
        "pending_cap": pending,
        "allowed_caps": list(ALLOWED_CAPS),
        "restart_required": payload["restart_required"],
        "restart_pending": restart_pending,
        **profiles,
    }


def _read_community_status(payload):
    if type(payload.get("profile_version")) is not int or payload["profile_version"] != 3:
        raise ValueError("unknown community USB profile protocol")
    active = payload.get("active_profile")
    pending = payload.get("pending_profile")
    allowed = payload.get("allowed_profiles")
    supported = payload.get("supported")
    known = COMMUNITY_PROFILE_CAPS
    reason = payload.get("reason")
    if (type(supported) is not bool or not isinstance(allowed, list)
            or len(allowed) > len(known)
            or any(not isinstance(item, str) or item not in known for item in allowed)
            or len(allowed) != len(set(allowed))
            or any(value is not None and (not isinstance(value, str) or value not in known)
                   for value in (active, pending))
            or (supported and (active is None or not allowed or reason is not None))
            or (not supported and (allowed or reason not in (
                "unverified_playback", "host_incompatible", "unavailable")))):
        raise ValueError("invalid community USB profile")
    owner_tool = {}
    if supported:
        vid = payload.get("vid_pid")
        host = payload.get("host")
        port = payload.get("port")
        if (not isinstance(vid, str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", vid)
                or vid.startswith("0000:") or not isinstance(host, str)
                or type(port) is not int or not 1 <= port <= 65535):
            raise ValueError("invalid community CLI target")
        address = ipaddress.IPv4Address(host)
        if address.is_unspecified or address.is_multicast:
            raise ValueError("invalid community player listener")
        owner_tool = {"vid_pid": vid, "host": str(address), "port": port}
    return {
        "supported": supported,
        "profile_version": 3,
        "active_cap": known.get(active),
        "pending_cap": known.get(pending),
        "active_profile": active,
        "pending_profile": pending,
        "allowed_caps": sorted({known[item] for item in allowed}),
        "allowed_profiles": allowed,
        "restart_required": active is not None and pending is not None and active != pending,
        "restart_pending": False,
        "reason": reason,
        **owner_tool,
    }


def _exchange(fields, socket_path=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(socket_path or _CONTROL_SOCKET)
        client.sendall(json.dumps(fields, separators=(",", ":")).encode() + b"\n")
        with client.makefile("rb") as stream:
            line = stream.readline(4097)
    if len(line) > 4096 or not line.endswith(b"\n"):
        raise ValueError("invalid host response")
    payload = json.loads(line)
    if not isinstance(payload, dict):
        raise ValueError("invalid host response")
    return payload


def _text(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def _loaded_id(module):
    try:
        note = (_MODULES / module / "notes/.note.gnu.build-id").read_bytes()
    except OSError:
        return None
    # ELF note on the NUC: little-endian namesz=4, descsz=20, NT_GNU_BUILD_ID.
    if len(note) == 36 and note[:16] == bytes.fromhex("040000001400000003000000474e5500"):
        return note[16:].hex()
    return None


def _marker(name):
    try:
        mode = (_BOOT / name).lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("invalid boot marker")
    return True


def _boot_audio():
    """Report the installed boot mode, independently of track or stream state."""
    args = (_text(_CMDLINE) or "").split()
    trials = [arg for arg in args if arg.partition("=")[0] == "nuc_l3_trial"]
    preview = "nuc_preview_050=1" in args and "nuc_ram_daily=1" in args
    ids = _loaded_id("xhci_hcd"), _loaded_id("snd_usb_audio")
    if not trials and not preview and not any(a == b for a, b in zip(ids, _L3_IDS)):
        return None  # Other RAM images keep their existing broker policy.
    try:
        dac = _text(_DAC / "usbid") == "152a:8750" and stat.S_ISDIR((_DAC / "pcm0p").stat().st_mode)
    except OSError:
        dac = False
    status = {"boot_audio": "unverified", "d90se_detected": dac}
    try:
        confirmed = _marker("confirmed")
        if _marker("rolling-back"):
            status["boot_audio"] = "rolling_back"
        elif _marker("rollback-next"):
            status["boot_audio"] = "rollback_pending"
        elif trials == [_L3_TRIAL] and ids == _L3_IDS and dac:
            params = _CAP_PARAMETER.parent
            if (_text(_CAP_PARAMETER) == "1" and _text(params / "source_pages_packets_per_urb") == "1"
                    and _text(params / "source_pages_batch_packets") == "0"):
                status["boot_audio"] = "l3_ready" if confirmed else "l3_confirming"
        elif not trials and preview and ids == _DAILY_IDS:
            status["boot_audio"] = "daily" if confirmed else "daily_confirming"
    except (OSError, ValueError):
        pass  # An unreadable rollback marker cannot establish readiness.
    return status


def request(action, **fields):
    boot = _boot_audio()
    if boot and boot["boot_audio"] != "daily":
        # Never delegate changes or a reboot to a broker on the trial image.
        if action != "status":
            return {"error": "unsupported"}, 503
        return {**_read_only_status(), **boot}, 200
    result, code = _broker_request(action, **fields)
    if boot and action == "status":
        result = {**result, **boot}
    return result, code


def _broker_request(action, **fields):
    try:
        if action == "status":
            try:
                community = _exchange({"action": "status"}, _COMMUNITY_SOCKET)
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                return _read_community_status(community), 200
        else:
            try:
                Path(_COMMUNITY_SOCKET).lstat()
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                return {"error": "unsupported"}, 503
        message = {"action": action, **fields}
        versioned = "cap" not in fields
        payload = _exchange({**message, "profile_version": 2} if versioned else message)
        # Older brokers reject the protocol field before dispatch. Never retry
        # ambiguous transport errors or a request an older broker cannot express.
        if versioned and payload.get("error") == "bad_request" and all(
                fields[key] in LEGACY_PROFILE_CAPS for key in ("profile", "expected_pending_profile") if key in fields):
            payload = _exchange(message)
        if "error" in payload:
            error = payload["error"]
            if isinstance(error, str) and error in _ERROR_STATUS and action != "status":
                return {"error": error}, _ERROR_STATUS[error]
            raise ValueError("host controls unavailable")
        if action == "reboot" and payload.get("ok") is True:
            return {"ok": True}, 200
        if action != "reboot":
            return _read_status(payload), 200
    except (OSError, ValueError, AttributeError):
        pass
    return (_read_only_status(), 200) if action == "status" else ({"error": "operation_failed"}, 503)
