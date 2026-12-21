#!/usr/bin/env python3
"""Collect a shareable subset of local TIDAL Extreme playback evidence."""

import argparse
import http.client
import ipaddress
import json
from pathlib import Path
import socket
import time


PARAMETERS = (
    "source_pages_packets_per_urb", "source_pages_urb_cap",
    "source_pages_batch_packets", "source_pages_average_feedback", "dma_roll_d90se",
    "source_pages_premap_mib",
)
MODULE = Path("/sys/module/snd_usb_audio/parameters")
MAX_RESPONSE = 1024 * 1024
OUTPUT_MODES = ("source-pages",)
OUTPUT_REASONS = (
    "alsa_prepare_failed", "unsupported_source_format", "source_format_unavailable",
    "unsupported_output", "unsupported_kernel", "unsupported_endpoint", "source_permission",
    "source_probe_failed", "source_open_failed", "source_bind_failed", "source_forward_failed",
    "source_start_failed", "start_completion_unknown", "pause_completion_unknown",
    "resume_completion_unknown", "invalid_completion", "completion_uncertain", "status_failed",
    "device_completion_error", "device_poll_failed",
)


def uint(value, limit=(1 << 64) - 1):
    return value if type(value) is int and 0 <= value <= limit else None


def flag(value):
    return value if type(value) is bool else None


def read_parameters():
    result = {}
    for name in PARAMETERS:
        try:
            value = (MODULE / name).read_text(encoding="ascii").strip()
            if name in {"source_pages_average_feedback", "dma_roll_d90se"} and value in {"Y", "N"}:
                result[name] = value == "Y"
            else:
                result[name] = uint(int(value), 0xFFFFFFFF)
        except (OSError, ValueError):
            result[name] = None
    return result


def receipt_reason(receipt):
    if receipt is None:
        return None
    reason = receipt.get("reason") if isinstance(receipt, dict) else None
    if reason in ("capacity", "no_lossless", "source", "download", "decode", "output", "device_lost"):
        return reason
    return "unknown"


def project_status(payload, device=None, targets=None):
    if not isinstance(payload, dict):
        raise ValueError
    route = payload.get("prepared_output")
    if not isinstance(route, dict):
        route = {}
    actual = route.get("actual")
    requested = route.get("requested")
    rejection = route.get("rejection")
    if not isinstance(rejection, dict):
        rejection = {}
    phase = rejection.get("phase")
    reason = rejection.get("reason")
    output_error = payload.get("prepared_output_error")
    if isinstance(output_error, str):
        error_mode, _, error_reason = output_error.partition(":")
        if requested not in OUTPUT_MODES:
            requested = error_mode
        if reason not in OUTPUT_REASONS:
            reason = error_reason
    quality = payload.get("tidal_source_quality")
    if not isinstance(quality, dict):
        quality = {}
    codec = quality.get("codec")
    # A restarted service can reuse a generation. Compare targets locally,
    # exposing only an ordinal scoped to these samples, never the epoch or IDs.
    key = tuple(payload.get(k) for k in ("playback_target", "alsa_driver", "alsa_device"))
    target = None
    if targets is not None and all(isinstance(v, str) and v.strip() for v in key):
        target = targets.setdefault(key, len(targets) + 1)
    availability = payload.get("dac_availability")
    if (isinstance(availability, dict) and availability.get("output_selected") is True
            and all(payload.get(k) == availability.get(k) for k in ("alsa_device", "alsa_driver", "dac_name"))):
        available = flag(availability.get("device_available"))
    else:
        available = None
    return {
        "target_number": target,
        "device_available": available,
        "playing": flag(payload.get("playing")),
        "current": (payload.get("session_host") is True and payload.get("source") == "tidal"
                    and payload.get("current_track_valid") is True
                    and payload.get("playback_state") == "playing"
                    and payload.get("output_selected") is True),
        "pending": payload.get("pending") is not None or bool(payload.get("tidal_memory_pending")),
        "failed_selection_reason": receipt_reason(payload.get("failed_selection")),
        "last_skip_reason": receipt_reason(payload.get("last_skip")),
        "device_match": None if device is None else payload.get("alsa_device") == device,
        "playback_error": payload.get("playback_state") == "error" or bool(output_error) or bool(rejection),
        "requested": requested if requested in OUTPUT_MODES else None,
        "actual": actual if actual == "source-pages" else None,
        "rejection_phase": phase if phase in ("prepare", "bind", "start") else None,
        "output_error_reason": reason if reason in OUTPUT_REASONS else None,
        "sample_rate": uint(payload.get("output_sample_rate"), 768000),
        "output_bits": uint(payload.get("output_bit_depth"), 64),
        "channels": uint(payload.get("output_channels"), 32),
        "codec": codec if codec in ("FLAC", "ALAC", "AAC") else None,
        "source_rate": uint(quality.get("sample_rate"), 768000),
        "source_bits": uint(quality.get("bit_depth"), 64),
        "generation": uint(route.get("generation")),
        "completion_known": flag(route.get("completion_known")),
        "completed_frames": uint(route.get("completed_frames")),
    }


def sample(host, port, device, targets):
    started = time.monotonic_ns()
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", "/status", headers={"Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                return {"error": "http_error", "http_status": response.status}
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            return {"error": "response_too_large"}
        evidence = project_status(json.loads(raw), device, targets)
        finished = time.monotonic_ns()
        return {"monotonic_ns": finished, "request_ns": finished - started, **evidence}
    except (OSError, http.client.HTTPException):
        return {"error": "connection_error"}
    except (ValueError, RecursionError):
        return {"error": "invalid_status"}
    finally:
        connection.close()


def window(first, last):
    if "error" in first or "error" in last:
        return {"result": "sample_unavailable"}
    if first["playback_error"] or last["playback_error"]:
        return {"result": "playback_error"}
    if first["failed_selection_reason"] or last["failed_selection_reason"]:
        return {"result": "selection_error"}
    if first["pending"] or last["pending"]:
        return {"result": "selection_pending"}
    if not first["current"] or not last["current"]:
        return {"result": "session_unconfirmed"}
    if first["device_match"] is False or last["device_match"] is False:
        return {"result": "device_mismatch"}
    if first["device_match"] is None or last["device_match"] is None:
        return {"result": "device_unchecked"}
    if first["device_available"] is False or last["device_available"] is False:
        return {"result": "device_unavailable"}
    if first["target_number"] is None or last["target_number"] is None:
        return {"result": "target_unknown"}
    if first["target_number"] != last["target_number"]:
        return {"result": "target_changed"}
    if first["playing"] is not True or last["playing"] is not True:
        return {"result": "not_playing_or_unknown"}
    if first["generation"] is None or last["generation"] is None:
        return {"result": "generation_unknown"}
    if first["generation"] != last["generation"]:
        return {"result": "generation_changed"}
    if first["actual"] != "source-pages" or last["actual"] != "source-pages":
        return {"result": "route_changed_or_unknown"}
    if any(first[k] != last[k] for k in ("sample_rate", "output_bits", "channels",
                                         "codec", "source_rate", "source_bits")):
        return {"result": "format_changed"}
    if (first["codec"] not in ("FLAC", "ALAC") or first["channels"] != 2
            or first["source_bits"] not in (16, 24)
            or first["source_bits"] != first["output_bits"]
            or first["source_rate"] != first["sample_rate"]
            or first["sample_rate"] not in (44100, 48000, 88200, 96000, 176400, 192000)):
        return {"result": "native_lossless_unconfirmed"}
    if first["completion_known"] is not True or last["completion_known"] is not True:
        return {"result": "completion_unknown"}
    if first["completed_frames"] is None or last["completed_frames"] is None:
        return {"result": "frames_unavailable"}
    frames = last["completed_frames"] - first["completed_frames"]
    duration_ns = last["monotonic_ns"] - first["monotonic_ns"]
    result = "advancing" if frames > 0 else "stalled" if frames == 0 else "counter_decreased"
    return {"result": result, "frame_delta": frames, "elapsed_ns": duration_ns,
            "device_checked": first["device_match"] is True and last["device_match"] is True}


def local_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
        if address.is_unspecified or address.is_multicast:
            raise ValueError
        if not address.is_loopback:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((str(address), 0))
        return str(address)
    except (OSError, ValueError):
        raise argparse.ArgumentTypeError("must be an IPv4 address of this host") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=local_ipv4, default="127.0.0.1", help="local IPv4 listener")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--device", required=True, help="expected local alsa_device value, compared without printing")
    parser.add_argument("--samples", type=int, default=5, choices=range(2, 21), metavar="2..20")
    parser.add_argument("--interval", type=float, default=2.0, metavar="SECONDS")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 0.25 <= args.interval <= 30:
        parser.error("use port 1..65535 and interval 0.25..30 seconds")

    parameters = read_parameters()
    targets = {}
    samples = [sample(args.host, args.port, args.device, targets)]
    for _ in range(1, args.samples):
        time.sleep(args.interval)
        samples.append(sample(args.host, args.port, args.device, targets))
    print(json.dumps({
        "schema_version": 2,
        "module_parameters": parameters,
        "samples": samples,
        "windows": [window(first, last) for first, last in zip(samples, samples[1:])],
    }, indent=2))


if __name__ == "__main__":
    main()
