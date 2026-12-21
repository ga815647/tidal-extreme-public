#!/usr/bin/env python3
"""Inspect and optionally save settings through the local TIDAL Extreme API."""

import argparse
import http.client
import ipaddress
import json
import socket


WARP = "/api/settings/tidal-warp"
USB = "/api/system/usb-urb"
CAPS = (0, 4, 5, 6)
LEGACY = {"16x6": 6, "24x4": 4, **{str(cap): cap for cap in CAPS}}
MODERN = {
    **LEGACY, **{str(cap): cap for cap in range(1, 7)},
    **{f"std{packets}x{cap}": cap for packets in range(1, 25) for cap in range(1, 7)},
}
COMMUNITY = {**{str(cap): cap for cap in range(7)},
             **{f"std{packets}x{cap}": cap for packets in range(1, 25) for cap in range(7)}}
HTTP_REASONS = ("unauthorized", "conflict", "restart_pending", "unsupported",
                "invalid_request", "bad_request", "warp_unavailable", "save_failed", "operation_failed",
                "outside_session", "warp_busy")


def local_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
        if address.is_unspecified or address.is_multicast:
            raise ValueError
        if not address.is_loopback:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((str(address), 0))
        return str(address)
    except (ValueError, OSError):
        raise argparse.ArgumentTypeError("must be an IPv4 address of this host") from None


def exchange(host, port, path, payload=None):
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        connection.request("GET" if body is None else "POST", path, body, headers)
        with connection.getresponse() as response:
            status = response.status
            if status in (404, 405, 501):
                return None, "endpoint_unavailable"
            raw = response.read(65537)
        if len(raw) > 65536:
            return None, "invalid_response"
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError):
            state = None
        if status != 200:
            reason = state.get("error") if isinstance(state, dict) else None
            return None, reason if reason in HTTP_REASONS else f"http_{status}"
        if not isinstance(state, dict):
            return None, "invalid_response"
        return state, None
    except (OSError, http.client.HTTPException):
        return None, "connection_error"
    finally:
        connection.close()


def warp_state(state):
    if (state.get("ok") is not True or type(state.get("available")) is not bool
            or type(state.get("enabled")) is not bool
            or state.get("route") not in ("direct", "direct_fallback", "warp_preferred")):
        raise ValueError
    result = {key: state[key] for key in ("available", "enabled", "route")}
    for key in ("manual", "running", "ready"):
        if key in state:
            if type(state[key]) is not bool:
                raise ValueError
            result[key] = state[key]
    return result


def community_state(state):
    supported = state.get("supported")
    active = state.get("active_profile")
    pending = state.get("pending_profile")
    allowed = state.get("allowed_profiles")
    reason = state.get("reason")
    if (type(supported) is not bool or not isinstance(allowed, list)
            or any(not isinstance(item, str) or item not in COMMUNITY for item in allowed)
            or any(value is not None and (not isinstance(value, str) or value not in COMMUNITY)
                   for value in (active, pending))
            or (supported and (active is None or not allowed or reason is not None))
            or (not supported and (allowed or reason not in ("unverified_playback", "host_incompatible", "unavailable")))):
        raise ValueError
    return {"available": supported, "protocol": "community_status", "reason": reason,
            "active_profile": active, "pending_profile": pending, "allowed_profiles": allowed,
            "restart_required": active is not None and pending is not None and active != pending}


def usb_state(state):
    boot = state.get("boot_audio")
    if boot in ("l3_ready", "l3_confirming", "daily_confirming", "unverified",
                "rollback_pending", "rolling_back"):
        detected = state.get("d90se_detected")
        return {"available": False, "reason": "boot_status_only", "boot_audio": boot,
                "d90se_detected": detected if type(detected) is bool else None}
    if state.get("profile_version") == 3:
        return community_state(state)
    active_cap = state.get("active_cap")
    if type(active_cap) is not int or not 0 <= active_cap <= 6:
        active_cap = None
    if state.get("supported") is False:
        return {"available": False, "active_cap": active_cap}
    pending_cap = state.get("pending_cap")
    restarting = state.get("restart_pending", False)
    restart_required = state.get("restart_required")
    allowed_caps = state.get("allowed_caps")
    if (state.get("supported") is not True or type(restarting) is not bool or type(restart_required) is not bool
            or active_cap is None or type(pending_cap) is not int or not isinstance(allowed_caps, list)
            or any(type(cap) is not int for cap in allowed_caps) or tuple(allowed_caps) != CAPS):
        raise ValueError
    if "allowed_profiles" in state:
        version = state.get("profile_version", 1)
        if type(version) is not int or version not in (1, 2):
            raise ValueError
        known = MODERN if version == 2 else LEGACY
        allowed = state["allowed_profiles"]
        active = state.get("active_profile")
        pending = state.get("pending_profile")
        if (not isinstance(allowed, list) or any(not isinstance(item, str) or item not in known for item in allowed)
                or not isinstance(active, str) or not isinstance(pending, str)
                or active not in allowed or pending not in allowed
                or known[active] != active_cap or known[pending] != pending_cap):
            raise ValueError
        protocol = f"profiles_v{version}"
    elif not any(key in state for key in ("profile_version", "active_profile", "pending_profile")):
        if pending_cap not in CAPS:
            raise ValueError
        active, pending = str(active_cap), str(pending_cap)
        allowed = [str(cap) for cap in CAPS]
        protocol = "legacy_caps"
    else:
        raise ValueError
    if restart_required != (active != pending):
        raise ValueError
    return {"available": True, "protocol": protocol, "active_profile": active, "pending_profile": pending,
            "active_cap": active_cap, "pending_cap": pending_cap, "allowed_profiles": allowed,
            "restart_required": restart_required, "restart_pending": restarting}


def setting(host, port, path, project, desired):
    def read_back():
        state, error = exchange(host, port, path)
        if error:
            return None, error
        try:
            return project(state), None
        except ValueError:
            return None, "unrecognized_state"

    before, error = read_back()
    result = {"before": before}
    if error:
        return {**result, "result": error}, desired is None
    if not before["available"]:
        reason = before.get("reason") or ("warp_not_provisioned" if path == WARP else "broker_unavailable")
        return {**result, "result": reason}, desired is None
    if before.get("protocol") == "community_status":
        return {**result, "result": "community_status_only"}, desired is None
    if desired is None:
        return {**result, "result": "available"}, True

    if path == WARP:
        field = "enabled"
        payload = {field: desired}
    else:
        field = "pending_profile"
        if before["restart_pending"]:
            return {**result, "result": "restart_pending"}, False
        if desired not in before["allowed_profiles"]:
            return {**result, "result": "profile_not_supported"}, False
        if before["protocol"] == "legacy_caps":
            return {**result, "result": "legacy_status_only"}, False
        payload = {"profile": desired, "expected_pending_profile": before[field]}

    if before[field] == desired:
        return {**result, "result": "already_selected"}, True
    _, error = exchange(host, port, path, payload)
    after, check_error = read_back()
    result["after"] = after
    if error or check_error:
        return {**result, "result": error or "read_back_failed", "read_back_error": check_error}, False
    if not after["available"] or after.get(field) != desired:
        return {**result, "result": "read_back_mismatch"}, False
    outcome = "saved_pending_restart" if path == USB and after["restart_required"] else "saved"
    return {**result, "result": outcome}, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=local_ipv4, default="127.0.0.1", help="local IPv4 listener")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--warp", choices=("on", "off"))
    parser.add_argument("--usb-profile", choices=MODERN, metavar="PROFILE")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("use port 1..65535")
    warp, warp_ok = setting(args.host, args.port, WARP, warp_state, {"on": True, "off": False}.get(args.warp))
    usb, usb_ok = setting(args.host, args.port, USB, usb_state, args.usb_profile)
    print(json.dumps({"warp": warp, "usb": usb}, indent=2))
    return 0 if warp_ok and usb_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
