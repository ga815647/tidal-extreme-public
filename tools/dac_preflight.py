"""Offline checks for one de-identified snapshot against the reference L3 route."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Significant sample bits. Padding in a 32-bit slot adds no PCM precision.
_PCM_BITS = {
    "S8": 8, "U8": 8, "S16_LE": 16, "S16_BE": 16,
    "S24_LE": 24, "S24_3LE": 24, "S24_32_LE": 24, "S32_LE": 32, "S32_BE": 32,
}
# Recognize complete ALSA names. A clipped token is inconclusive.
_FORMATS = {
    *_PCM_BITS, "FLOAT_LE", "FLOAT64_LE", "DSD_U8", "DSD_U16_LE", "DSD_U32_LE",
    "DSD_U16_BE", "DSD_U32_BE",
}
_FIELDS = ("Format", "Channels", "Rates", "Bits")
_SOURCE_PAGES_RATES = {44100, 48000, 88200, 96000, 176400, 192000}


def _playback_blocks(stream: str, rate: int, source_bits: int | None):
    """Yield one mapping per altset. An empty mapping means missing evidence."""
    saw_section = False
    state = None
    interface = None
    block = {}
    for raw in stream.splitlines():
        line = raw.strip()
        if not line:
            continue
        if state == "fields" and any(name.startswith(line) for name in _FIELDS):
            # A clipped field (especially Bits) can invalidate this very altset.
            yield {}
            block = {}
            # "C" could also start Capture. Wait for a fresh Playback header.
            state = None if "Capture:".startswith(line) else "altset"
        elif (
            line.startswith(("Playback", "Capture"))
            or "Playback:".startswith(line)
            or "Capture:".startswith(line)
        ):
            # Only an intact Playback header can authorize the following blocks.
            if state is not None:
                yield block
            state = "interface" if line == "Playback:" else None
            saw_section = True
            block = {}
            if line not in ("Playback:", "Capture:"):
                yield {}
        elif state is None or re.fullmatch(r"(Interface|Altset)\s*=\s*[0-9]+", line):
            continue
        elif "Interface".startswith(line) or "Altset".startswith(line):
            # A clipped heading leaves any preceding complete altset intact.
            yield block
            yield {}
            block = {}
            state = "interface"
        elif line.startswith("Interface"):
            if state != "interface":
                yield block
            block = {}
            header = re.fullmatch(r"Interface\s+([0-9]+)", line)
            interface = header.group(1) if header else None
            state = "altset" if header else "interface"
        elif line.startswith("Altset"):
            if state != "altset":
                yield block
            block = {}
            header = re.fullmatch(r"Altset\s+([0-9]+)", line)
            if state != "interface" and header:
                block["location"] = (interface, header.group(1))
                state = "fields"
            else:
                state = "interface"
        elif state == "fields":
            key, _, value = line.partition(":")
            if key in _FIELDS:
                block[key] = "" if key in block else value.strip()
    if state == "fields" and not stream.endswith(("\r", "\n")):
        if line.startswith("Rates:"):
            # A clipped rate need not invalidate other explicit rates.
            tail = line.partition(":")[2].rsplit(",", 1)[-1].strip()
            if tail and tail != str(rate) and str(rate).startswith(tail):
                yield {}
        elif line.startswith("Bits:"):
            # Could one final digit start a lossless two-digit bit depth?
            bits = block["Bits"]
            width = _PCM_BITS.get(block.get("Format"), 64)
            possible = range(max(10, source_bits or 0), width + 1)
            if len(bits) == 1 and any(str(n).startswith(bits) for n in possible):
                block["Bits"] = ""
    if state is not None or not saw_section:
        yield block


def match_playback(
    stream: str, rate: int, channels: int, pcm: str, *, source_bits: int | None = None,
    location: tuple[str, str] | None = None,
) -> str:
    """Match only explicit rates, channels and formats within one altset."""
    if source_bits is not None and pcm in _PCM_BITS and source_bits > _PCM_BITS[pcm]:
        return "unsupported"
    result = "unsupported"
    for block in _playback_blocks(stream, rate, source_bits):
        if location and block.get("location", location) != location:
            continue
        fmt = block.get("Format", "")
        count = block.get("Channels", "")
        rates = block.get("Rates", "")
        if not (
            fmt in _FORMATS
            and re.fullmatch(r"[1-9][0-9]*", count)
            and re.fullmatch(r"[1-9][0-9]*(?:,\s*[1-9][0-9]*)*", rates)
        ):
            result = "unknown"
        elif fmt == pcm and count == str(channels) and str(rate) in re.split(r",\s*", rates):
            # Some devices advertise fewer significant bits than the PCM container.
            if "Bits" in block:
                bits = block["Bits"]
                if (not re.fullmatch(r"[1-9][0-9]?", bits)
                        or int(bits) > _PCM_BITS.get(fmt, 64)):
                    result = "unknown"
                    continue
                if source_bits is not None and int(bits) < source_bits:
                    continue
            return "match"
    return result


def _select(devices, device):
    if device is None and len(devices) == 1:
        device = devices[0].get("id")
    if not isinstance(device, str) or not re.fullmatch(r"dac-[1-9][0-9]*", device):
        return None
    matches = [d for d in devices if d.get("id") == device]
    return matches[0] if len(matches) == 1 else None


def _decision(host, dac, request, capability):
    rate, channels, pcm = request["rate"], request["channels"], request["pcm"]
    bits = request["source_bits"]
    if pcm in _PCM_BITS and bits > _PCM_BITS[pcm]:
        return "unsupported", "bit_depth_loss", "Check a format preserving all source bits."
    if channels != 2 or pcm != "S32_LE" or rate not in _SOURCE_PAGES_RATES or bits not in (16, 24):
        return "unsupported", "outside_profile", "Compare native lossless PCM with the reference L3 profile."
    checks = (
        (host, "kernel", "Compare the running kernel ABI with the target build."),
        (host, "loaded_pair", "Compare loaded xhci_hcd and snd_usb_audio build IDs with the release."),
        (dac, "driver_target", "Compare the active driver target with the selected DAC."),
        (dac, "usb_path", "Check PCI xHCI, root port, USB descriptors, endpoints, DMA and IOMMU."),
        (request, "player_format", "Verify the player preserves the source rate, channels and bits."),
    )
    missing = None
    for obj, name, step in checks:
        flag = obj.get(name + "_match")
        if flag is False:
            return "unsupported", name + "_mismatch", step
        if flag is not True and missing is None:
            missing = "unknown", name + "_unknown", step

    if capability == "unsupported":
        return "unsupported", "no_playback_tuple", "Check the DAC for one lossless playback altset."
    if capability == "match":
        # A tuple can be advertised on a different interface than L3 binds.
        # The reference descriptor fixes 32 valid bits even for 16/24-bit sources.
        capability = match_playback(dac["stream"], rate, channels, pcm, source_bits=32, location=("1", "1"))
        if capability == "unsupported":
            return "unsupported", "l3_altset_mismatch", "Check Playback Interface 1, Altset 1 for this format."
    if missing:
        return missing
    if capability == "unknown":
        return "unknown", "stream_incomplete", "Collect complete Playback altsets with discrete rates."
    if dac.get("permitted") is False:
        return "unknown", "permission_denied", "Review the player account's PCM permissions."
    if dac.get("permitted") is not True:
        return "unknown", "permission_unknown", "Check PCM permissions for the player account."
    if dac.get("busy") is True:
        return "unknown", "device_busy", "Retry after the current PCM owner releases the device."
    if dac.get("busy") is not False:
        return "unknown", "busy_unknown", "Check PCM ownership at the time of the snapshot."
    return "pending_playback", "trial_required", "Verify Source Pages completion on this host and DAC."


def _validate(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("host"), dict):
        raise ValueError
    devices = snapshot.get("devices")
    requests = snapshot.get("requests")
    if not isinstance(devices, list) or not isinstance(requests, list) or not requests:
        raise ValueError
    for dac in devices:
        if not isinstance(dac, dict):
            raise ValueError
        if dac.get("stream") is not None and not isinstance(dac["stream"], str):
            raise ValueError
    # Only these four fields can cross the reporting boundary.
    limits = {"rate": 1536000, "channels": 256, "source_bits": 64}
    for req in requests:
        if not isinstance(req, dict) or not isinstance(req.get("pcm"), str) or req["pcm"] not in _FORMATS:
            raise ValueError
        for name, upper in limits.items():
            if type(req.get(name)) is not int or not 1 <= req[name] <= upper:
                raise ValueError


def assess(snapshot: dict, device: str | None) -> list[dict]:
    """Return one decision per request, without exposing device or host data."""
    _validate(snapshot)
    devices = snapshot["devices"]
    dac = _select(devices, device)
    rows = []
    for request in snapshot["requests"]:
        capability = "unknown"
        if not devices:
            decision = "unknown", "no_device", "Connect the intended DAC and refresh the snapshot."
        elif dac is None:
            decision = "unknown", "select_device", "Select a unique snapshot ID with --device dac-N."
        else:
            capability = match_playback(dac.get("stream") or "", request["rate"], request["channels"],
                                        request["pcm"], source_bits=request["source_bits"])
            decision = _decision(snapshot["host"], dac, request, capability)
        status, reason, step = decision
        rows.append({
            "rate": request["rate"], "channels": request["channels"],
            "pcm": request["pcm"], "source_bits": request["source_bits"],
            "endpoint": capability, "status": status, "reason": reason, "next_step": step,
            "tuning_1x1": "unverified",
        })
    return rows


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse otherwise echoes option names, paths and values to stderr.
        raise ValueError


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject_constant(value):
    raise ValueError


def main(argv: list[str]) -> int:
    parser = _Parser(prog="dac_preflight.py", allow_abbrev=False)
    parser.add_argument("--snapshot", required=True, action="append", metavar="FILE")
    parser.add_argument("--device", action="append", metavar="dac-N")
    try:
        args = parser.parse_args(argv)
        if len(args.snapshot) != 1 or len(args.device or []) > 1:
            raise ValueError
        path = Path(args.snapshot[0])
        if not path.is_file():
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
        rows = assess(data, args.device[0] if args.device else None)
    except (OSError, ValueError, RecursionError):
        print("Invalid arguments or snapshot. Check --help and the UTF-8 JSON schema.", file=sys.stderr)
        return 2
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
