#!/usr/bin/env python3
"""List ALSA streams, then screen one explicitly selected stream without opening PCM."""
import argparse
import json
from pathlib import Path
import re
import runpy
import sys

HERE = Path(__file__).resolve().parent
if len(HERE.parents) < 4 or not (HERE.parents[3] / "tools/dac_preflight.py").is_file():
    raise SystemExit("Missing tools/dac_preflight.py. Keep the Skill in the complete source export.")
ENGINE = HERE.parents[3] / "tools/dac_preflight.py"
checker = runpy.run_path(str(ENGINE))


def read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def number(path, pattern, base=10):
    value = read(path).strip()
    return int(value, base) if re.fullmatch(pattern, value) else None


def loaded_id(root, module):
    """Read the running reference modules' GNU note layout, never the file on disk."""
    try:
        note = (root / "sys/module" / module / "notes/.note.gnu.build-id").read_bytes()
    except OSError:
        return None
    if len(note) == 36 and note[:16] == bytes.fromhex("040000001400000003000000474e5500"):
        return note[16:].hex()
    return None


def usb(root, card):
    path = root / f"sys/class/sound/card{card}/device"
    try:
        node = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return {}
    for directory in (node, *node.parents):
        if not directory.is_relative_to(root / "sys"):
            break
        if (directory / "idVendor").exists() or (directory / "idProduct").exists():
            values = [number(directory / name, "[0-9A-Fa-f]{4}", 16)
                      for name in ("idVendor", "idProduct", "bcdDevice")]
            vendor, model, revision = values
            return {
                "vid_pid": f"{vendor:04x}:{model:04x}" if None not in (vendor, model) else None,
                "bcd_device": f"{revision:04x}" if revision is not None else None,
                "speed_mbps": number(directory / "speed", "[0-9]{1,6}"),
            }
    return {}


def target(root, device):
    params = root / "sys/module/snd_usb_audio/parameters"
    speed = device.get("speed_mbps")
    model = device.get("vid_pid")
    if not model or speed is None:
        return "unknown"
    if speed != 480:
        return "speed_mismatch"
    if model != "152a:8750":
        return "different_model"
    revision = device.get("bcd_device")
    if revision is None:
        return "unknown"
    if revision != "0188":
        return "different_revision"
    enabled = read(params / "dma_roll_d90se").strip()
    if enabled in ("Y", "1"):
        return "reference_id"
    return "reference_disabled" if enabled in ("N", "0") else "unknown"


def scan(root, card=None, stream=None, bits=24, pcm="S32_LE"):
    root = Path(root).resolve()
    ids = {module: loaded_id(root, module) for module in ("xhci_hcd", "snd_usb_audio")}
    entries = {}
    for path in (root / "proc/asound").glob("card*/stream*"):
        names = re.fullmatch(r"card([0-9]+)/stream([0-9]+)", path.parent.name + "/" + path.name)
        if names and path.is_file():
            entries[tuple(map(int, names.groups()))] = path
    devices = {n: usb(root, n) for n in {card_no for card_no, _ in entries}}
    if card is None or stream is None:
        return {"result": "select_stream" if entries else "no_stream", "loaded_build_ids": ids,
                "streams": [dict(card=n, stream=k, **devices[n]) for n, k in sorted(entries)]}
    if (card, stream) not in entries:
        return {"result": "stream_unavailable"}
    path = entries[card, stream]
    text = read(path)
    if not text.strip():
        return {"result": "stream_unreadable"}
    identity = devices[card]
    kind = target(root, identity)
    # Never infer a loaded pair, DMA path, service permissions or player format
    # from enumeration. Even the loaded IDs need an independent comparison.
    device = dict(id="dac-1", stream=text)
    if kind in {"speed_mismatch", "different_model", "different_revision", "reference_disabled"}:
        device["driver_target_match"] = False
    requests = [dict(rate=rate, channels=2, pcm=pcm, source_bits=bits)
                for rate in sorted(checker["_SOURCE_PAGES_RATES"])]
    rows = checker["assess"](dict(devices=[device], host={}, requests=requests), "dac-1")
    return dict(result="inventory_only", card=card, stream=stream, target=kind,
                checks=rows, loaded_build_ids=ids, **identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--card", type=int)
    parser.add_argument("--stream", type=int)
    parser.add_argument("--bits", type=int, choices=(16, 24), default=24)
    parser.add_argument("--pcm", choices=("S16_LE", "S32_LE"), default="S32_LE")
    args = parser.parse_args()
    if (args.card is None) != (args.stream is None):
        parser.error("specify both --card and --stream, or neither")
    if sys.platform != "linux":
        parser.error("run on the Linux playback host")
    print(json.dumps(scan(Path("/"), args.card, args.stream, args.bits, args.pcm), indent=2))


if __name__ == "__main__":
    main()
