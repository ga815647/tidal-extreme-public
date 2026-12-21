"""Shared checks for the Debian preparation host and its RAM boot."""

from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import re
import subprocess

KERNEL = "7.3.4-nuc-rt-cpucross"
TRIAL = "nuc-l3-one-12452d55159b783c"
PCI = Path("/sys/bus/pci/devices/0000:00:14.0")
DESCRIPTORS = "42b618b3fa9cdbfebff8adf029f5cfb430d3632842f2515c1ed57d6901f57e8d"
IDS = {"xhci_hcd": "73be7d31217355836e63c4ebf5085c8d779acad9",
       "snd_usb_audio": "a2043fb6fc5b79600166035a5445694983c87ac2"}
PARAMS = dict(source_pages_packets_per_urb="1", source_pages_urb_cap="1",
              source_pages_batch_packets="0", source_pages_premap_mib="4096",
              source_pages_average_feedback="Y", dma_roll_d90se="Y", dma_roll_trace="N")
USER = "tidal-extreme"
HOME = Path("/var/lib/tidal-extreme")
OPT = Path("/opt/tidal-extreme")
DISK = Path("/var/lib/extreme-host")
RUN = Path("/run/nuc-ram-daily")
CONFIG = Path("/etc/tidal-extreme/host.json")
GIB = 1 << 30


def require(condition, message):
    if not condition:
        raise ValueError(message)


def output(*args):
    return subprocess.check_output(args, text=True, timeout=15).strip()


def read(path):
    return path.read_text(encoding="ascii").strip()


def cpulist(spec):
    result = set()
    for group in spec.split(","):
        require(re.fullmatch(r"[0-9]{1,4}(-[0-9]{1,4})?", group), "Invalid CPU list")
        first, _, last = group.partition("-")
        lo, hi = int(first), int(last or first)
        require(lo <= hi < 1024, "CPU outside supported range")
        items = set(range(lo, hi + 1))
        require(result.isdisjoint(items), "Duplicate CPU")
        result.update(items)
    return result


def roles(audio, work, allowed, root=Path("/sys/devices/system/cpu")):
    require(re.fullmatch("[0-9]{1,4}", audio), "Choose one writer CPU")
    writer, workers = cpulist(audio).pop(), cpulist(work)
    online = cpulist(read(root / "online"))
    require(({writer} | workers) <= online & allowed, "CPU offline or outside allowed cpuset")

    def siblings(cpu):
        members = cpulist(read(root / f"cpu{cpu}/topology/thread_siblings_list"))
        require(cpu in members, "Missing CPU topology")
        return members

    reserved = siblings(writer)
    for cpu in workers:
        require(reserved.isdisjoint(siblings(cpu)), "Writer and work must use distinct physical cores")
    return writer, sorted(workers)


def attributes(directory, expected):
    for key, value in expected.items():
        require(read(directory / key) == value, f"Unsupported {directory.name}/{key}")


def match_usb(controller, device):
    require(controller.name == PCI.name and device.parent.parent == controller
            and re.fullmatch(r"usb[0-9]+", device.parent.name)
            and device.name == device.parent.name[3:] + "-5", "Expected physical xHCI root port 5")
    attributes(controller, {"vendor": "0x8086", "device": "0x4ded", "revision": "0x01",
                            "class": "0x0c0330"})
    attributes(device, dict(devpath="5", idVendor="152a", idProduct="8750", speed="480",
                            bcdDevice="0188", authorized="1", bConfigurationValue="1"))
    blob = (device / "descriptors").read_bytes()
    require(len(blob) == 600 and sha256(blob).hexdigest() == DESCRIPTORS,
            "D90SE descriptor pair does not match the signed driver")


def dac():
    usb = [p.parent.resolve(strict=True) for p in Path("/sys/bus/usb/devices").glob("*/idVendor")
           if read(p) == "152a" and read(p.parent / "idProduct") == "8750"]
    require(len(usb) == 1, "Expected one D90SE")
    match_usb(PCI.resolve(strict=True), usb[0])
    require((PCI / "driver").resolve(strict=True).name == "xhci_hcd", "Wrong xHCI driver")
    card = Path("/proc/asound/D90SE").resolve(strict=True)
    require(re.fullmatch("card[0-9]+", card.name) and read(card / "usbid") == "152a:8750",
            "Unexpected D90SE card")
    require(usb[0] in (Path("/sys/class/sound") / card.name).resolve(strict=True).parents,
            "ALSA and physical USB device disagree")
    attributes(card / "pcm0p/sub0", {"status": "closed"})
    return card.name[4:]


def irq_policy(controller, writer, apply, root=Path("/proc/irq")):
    # Only MSI vectors belonging exclusively to the matched PCI function.
    vectors = list((controller / "msi_irqs").iterdir())
    require(vectors and all(p.name.isdigit() and int(p.name) > 0 for p in vectors),
            "Expected private xHCI MSI vectors")
    for vector in vectors:
        irq = root / vector.name
        requested = irq / "smp_affinity_list"
        if apply:
            requested.write_text(f"{writer}\n", encoding="ascii")
        for path in (requested, irq / "effective_affinity_list"):
            require(cpulist(read(path)) == {writer}, f"Unverified xHCI IRQ {vector.name}")


def loaded_modules(root=Path("/sys/module")):
    for module, expected in IDS.items():
        folder = root / module
        note = (folder / "notes/.note.gnu.build-id").read_bytes()
        require(note == bytes.fromhex("040000001400000003000000474e5500" + expected)
                and "E" not in read(folder / "taint"), f"Wrong or untrusted {module}")
    attributes(root / "snd_usb_audio/parameters", PARAMS)


def app(config):
    return OPT / ("nuc-candidate-" + config["player_revision"][:7])


def local_network(listen):
    ip = ipaddress.IPv4Address(listen)
    require(any(ip in ipaddress.IPv4Network(network)
                for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "Private IPv4 required")
    interfaces = json.loads(output("ip", "-j", "-4", "addr", "show", "up"))
    matches = [item["ifname"] for item in interfaces
               if any(entry["local"] == listen for entry in item["addr_info"])]
    require(len(matches) == 1, "LAN address must be assigned on this host")
    iface = Path("/sys/class/net") / matches[0]
    require((iface / "device").exists() and not (iface / "wireless").exists()
            and not (iface / "phy80211").exists() and read(iface / "carrier") == "1"
            and any(r.get("dev") == iface.name for r in json.loads(output("ip", "-j", "-4", "route",
                                                                          "show", "default"))),
            "Expected wired LAN with a default route")
    require(output("systemctl", "is-active", "ssh.service") == "active"
            and output("timedatectl", "show", "-p", "NTPSynchronized", "--value") == "yes",
            "Verify SSH and time synchronization")


def physical_host():
    virt = subprocess.run(["systemd-detect-virt"], capture_output=True, text=True)
    require(virt.returncode == 1 and virt.stdout.strip() == "none"
            and "hypervisor" not in read(Path("/proc/cpuinfo")).split(), "Physical CPU required")
