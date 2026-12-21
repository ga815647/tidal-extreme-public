"""Prepare a new, inert Debian boot candidate. No boot selection or restart."""

import argparse
from hashlib import sha256
import json
import os
import platform
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import host  # noqa: E402
from host import KERNEL, output, read, require  # noqa: E402

BUILDER = runpy.run_path(str(HERE / "build.py"))
PINS = BUILDER["PINS"]
BOOT = Path("/boot/extreme-public")
MODULES = Path("/usr/lib/modules") / KERNEL
KO = {"xhci-hcd.ko": "drivers/usb/host", "snd-usb-audio.ko": "sound/usb"}


def run(*args):
    subprocess.run(args, check=True)


def menu(config, mode):
    require(mode in ("trial", "daily"), "Invalid boot mode")
    uuid, writer = config["uuid"], config["writer"]
    entry = f'extreme-{mode}-{config["player_revision"][:12]}'
    args = [f"root=UUID={uuid}", "ro", "noresume", "systemd.gpt_auto=0", f"extreme_mode={mode}",
            "nuc_ram_daily=1", "nuc_whole_track_dma=1", "nuc_preview_050=1",
            "nuc_usb_profile=std1x1", f"nuc_l3_trial={host.TRIAL}",
            f"isolcpus=domain,{writer}", f"nohz_full={writer}"]
    if writer == 0:
        args += ["nuc_cpu0_daily=1", "nuc_cpu0_freeze=1"]
    for name, value in host.PARAMS.items():
        args.append(f"snd_usb_audio.{name}=" + {"Y": "1", "N": "0"}.get(value, value))
    return f"""menuentry 'Extreme public {mode}' --id '{entry}' {{
    search --no-floppy --fs-uuid --set=root {uuid}
    linux /boot/extreme-public/vmlinuz {' '.join(args)}
    initrd /boot/extreme-public/initrd
}}
"""


def ram_hook(config):
    require(re.fullmatch("[a-z_][a-z0-9_-]{0,30}", config["admin"])
            and re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", config["uuid"])
            and type(config["ram_mib"]) is int and config["ram_mib"] > 0, "Invalid RAM target")
    script = (HERE / "ram-root.sh").read_text()
    return (script.replace("@ADMIN@", config["admin"]).replace("@UUID@", config["uuid"])
            .replace("@KERNEL@", KERNEL).replace("@SIZE@", str(config["ram_mib"])))


def verify_initrd(root, script):
    hooks = list(root.rglob("scripts/local-bottom/extreme"))
    require(len(hooks) == 1 and hooks[0].read_bytes() == script and os.access(hooks[0], os.X_OK),
            "RAM root hook missing or changed")
    for name in KO:
        modules = list(root.rglob(name + "*"))
        require(len(modules) == 1 and KERNEL in modules[0].parts and modules[0].name == name
                and sha256(modules[0].read_bytes()).hexdigest() == PINS[name],
                f"Wrong initramfs module {name}")


def stage_kernel(inputs, boot, config):
    script = ram_hook(config).encode()
    boot.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir="/var/tmp") as work:
        root = Path(work)
        image = inputs / ("linux-image-" + BUILDER["SUFFIX"])
        run("dpkg-deb", "-x", image, root)
        tree = root / "lib/modules" / KERNEL
        for name, relative in KO.items():
            module = tree / "kernel" / relative / name
            module.with_suffix(".ko.xz").unlink()
            shutil.copyfile(inputs / name, module)
            require(sha256(module.read_bytes()).hexdigest() == PINS[name]
                    and output("modinfo", "-F", "signer", module)
                    and output("modinfo", "-F", "vermagic", module).split()[0] == KERNEL,
                    f"Unexpected {name}")
        shutil.copyfile(root / "boot" / f"config-{KERNEL}", tree / f"config-{KERNEL}")
        shutil.copyfile(root / "boot" / f"vmlinuz-{KERNEL}", boot / "vmlinuz")
        shutil.copytree(tree, MODULES, symlinks=True)
        run("depmod", "-a", KERNEL)
        conf = root / "initramfs-tools"
        shutil.copytree("/etc/initramfs-tools", conf, symlinks=True)
        (conf / "conf.d/extreme").write_text("MODULES=most\nBUSYBOX=y\nRESUME=none\n")
        with (conf / "modules").open("a") as stream:
            stream.write("\nxhci-hcd\nxhci-pci\nsnd-usb-audio\n")
        hook = conf / "scripts/local-bottom/extreme"
        hook.parent.mkdir(exist_ok=True, parents=True)
        hook.write_bytes(script)
        hook.chmod(0o755)
        run("mkinitramfs", "-d", conf, "-o", boot / "initrd", KERNEL)
        run("unmkinitramfs", boot / "initrd", root / "verify")
        verify_initrd(root / "verify", script)


def overlay(root, config):
    """Generate only new RAM-side files. No systemctl and no enable links here."""
    units = root / "etc/systemd/system"
    lib = root / "usr/local/libexec/tidal-extreme"
    settings = root / "etc/tidal-extreme"
    home = root / "var/lib/tidal-extreme/.config/hiresti"
    for path in (units, lib, settings, home):
        path.mkdir(parents=True)
    for script in ("runtime.py", "host.py", "storage.py"):
        shutil.copyfile(HERE / script, lib / script)
    for name in BUILDER["FREEZE"]:
        text = (HERE.parent / "steady-freeze" / name).read_text()
        folder = lib if name.endswith(".py") else units
        (folder / name).write_text(text.replace("srova", host.USER))
    (settings / "host.json").write_text(json.dumps(config, sort_keys=True))
    (home / "srova_settings.json").write_text(json.dumps({
        "tidal_ram_limit_bytes": 6 * host.GIB, "tidal_disk_limit_bytes": 8 * host.GIB,
        "tidal_pcm_limit_bytes": 4 * host.GIB}))
    app = host.app(config).as_posix()
    work = " ".join(map(str, config["work"]))
    (settings / "ram.env").write_text(f"""HOME=/var/lib/tidal-extreme
SROVA_STATE_DIR=/var/lib/tidal-extreme
SROVA_PORT=8081
SROVA_SERVICE_NAME=tidal-extreme.service
SROVA_RAM_DAILY=1
SROVA_RAM_DAILY_CACHE_SOCKET=/run/nuc-ram-daily/cache.sock
SROVA_TIDAL_AUDIO_CACHE_DIR=/run/nuc-ram-daily/audio
SROVA_ACCOUNT_SYNC_SOCKET=/run/nuc-ram-daily/account.sock
SROVA_RAM_DAILY_FREEZE_SOCKET=/run/nuc-ram-daily/playback-freeze.sock
SROVA_SESSION_HOST=1
SROVA_SESSION_PROBE=0
SROVA_SESSION_WIDTH=4
SROVA_SESSION_FLAC_GST=1
SROVA_FORCE_CLI_AUDIO=1
SROVA_PREPARED_PCM_CPU={config['writer']}
SROVA_NATIVE_FLAC_WORKER={app}/bin/srova-native-flac-worker
SROVA_NATIVE_FLAC_WORKER_SHA256={config['native_flac_worker_sha256']}
""")
    for role in ("cache", "account"):
        (units / f"extreme-{role}.socket").write_text(f"""[Socket]
ListenStream=/run/nuc-ram-daily/{role}.sock
Accept=yes
SocketGroup=tidal-extreme
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes
""")
        (units / f"extreme-{role}@.service").write_text(f"""[Service]
ExecStart=/usr/bin/python3 -IB /usr/local/libexec/tidal-extreme/storage.py {role}
StandardInput=socket
StandardOutput=journal
CPUAffinity={work}
UMask=0077
RuntimeMaxSec=25
""")
    sockets = "extreme-cache.socket extreme-account.socket nuc-playback-freeze.socket"
    script = "/usr/local/libexec/tidal-extreme/runtime.py"
    (units / "tidal-extreme.service").write_text(f"""[Unit]
Description=Extreme public RAM player
AssertKernelVersion={KERNEL}
Requires={sockets}
Wants=network-online.target systemd-time-wait-sync.service ssh.service
After=network-online.target systemd-time-wait-sync.service ssh.service sound.target {sockets}

[Service]
Type=exec
User=tidal-extreme
Group=tidal-extreme
SupplementaryGroups=audio
WorkingDirectory={app}
EnvironmentFile=/etc/tidal-extreme/ram.env
CPUAffinity={work}
LimitRTPRIO=60
LimitNICE=25
LimitMEMLOCK=4296015872
UMask=0077
TimeoutStartSec=120
TimeoutStopSec=45
ExecStartPre=+/usr/bin/python3 -IB {script} preflight
ExecStartPre=/usr/bin/sha256sum --strict --quiet -c SHA256SUMS
ExecStart=/opt/tidal-extreme/venv/bin/python -IB {script} launch
ExecStartPost=+/usr/bin/python3 -IB {script} confirm
ExecStopPost=+/usr/bin/python3 -IB {script} cleanup
""")


def disk_plan(mounts, part_type, disk, parent_type, transport, removable):
    require(len(set(mounts)) == 1, "All system paths must be on the root partition")
    mount, fstype, device, uuid = mounts[0].split()
    require(mount == "/" and fstype == "ext4" and part_type == "part"
            and parent_type == "disk" and removable == "0", "Dedicated plain ext4 partition required")
    patterns = {"mmc": r"mmcblk[0-9]+", "nvme": r"nvme[0-9]+n[0-9]+", "sata": "[a-z]+"}
    require(transport in patterns and re.fullmatch(patterns[transport], disk)
            and re.fullmatch("/dev/" + disk + ("p" if disk[-1].isdigit() else "") + "[0-9]+", device),
            "Expected an internal eMMC, SATA or NVMe partition")
    return dict(uuid=uuid, disk=disk, device=device)


def root_disk():
    mounts = [output("findmnt", "-nro", "TARGET,FSTYPE,SOURCE,UUID", "-T", path)
              for path in ("/", "/boot", "/boot/grub", "/usr", "/opt", "/etc", "/var", "/home")]
    device = output("findmnt", "-nro", "SOURCE", "-T", "/")
    disk = output("lsblk", "-dnro", "PKNAME", device)
    parent = Path("/sys/class/block") / disk
    transport = output("lsblk", "-dnro", "TRAN", "/dev/" + disk)
    if disk.startswith("mmcblk") and read(parent / "device/type") == "MMC":
        transport = "mmc"
    plan = disk_plan(mounts, output("lsblk", "-dnro", "TYPE", device), disk,
                     output("lsblk", "-dnro", "TYPE", "/dev/" + disk), transport, read(parent / "removable"))
    require((Path("/dev/disk/by-uuid") / plan["uuid"]).resolve(strict=True) == Path(device)
            and len(read(parent / "inflight").split()) == 2, "Disk identification failed")
    return plan


def budget(total, base, free):
    size = (total - 7 * host.GIB) // (1 << 20)
    require((size << 20) >= base + 2 * host.GIB, "Insufficient memory for RAM root and playback")
    require(free >= 22 * host.GIB, "Need 22 GiB free for staging, cache and disk reserve")
    return size


def wheels(directory, pin):
    manifest = BUILDER["read"](directory / "SHA256SUMS")
    require(sha256(manifest).hexdigest() == pin.lower(), "Wrong wheel manifest digest")
    files = {p.name: BUILDER["read"](p) for p in directory.iterdir() if p.name != "SHA256SUMS"}
    require(files and all(re.fullmatch(r"[a-zA-Z0-9_.+-]+\.whl", name) for name in files)
            and BUILDER["RELEASE"]["sums"](files) == manifest, "Wrong wheel inventory")
    return files


def preflight(args, release):
    import grp
    import pwd
    require(os.geteuid() == 0, "Use sudo for complete read-only GRUB and host checks")
    os_info = platform.freedesktop_os_release()
    require(os_info["ID"] == "debian" and os_info["VERSION_ID"] == "13"
            and output("dpkg", "--print-architecture") == "amd64" and platform.machine() == "x86_64"
            and sys.version_info[:2] == (3, 13) and Path("/lib").resolve() == Path("/usr/lib"),
            "Debian 13 amd64 merged /usr and Python 3.13 required")
    host.physical_host()
    host.local_network(args.listen)
    writer, work = host.roles(args.audio_cpu, args.work_cpus, os.sched_getaffinity(0))
    host.dac()
    require(any((host.PCI / "msi_irqs").iterdir()), "Missing private xHCI IRQs")
    if Path("/sys/firmware/efi").exists():
        secure, = Path("/sys/firmware/efi/efivars").glob("SecureBoot-*")
        require(secure.read_bytes()[4:] == b"\x00", "Secure Boot trust not established")
    require(not output("ss", "-H", "-ltn", "sport", "=", ":8081"), "Port 8081 is busy")
    for path in (BOOT, MODULES, host.OPT, host.DISK, host.HOME, Path("/boot/grub/custom.cfg"),
                 Path("/etc/tidal-extreme"), Path("/usr/local/libexec/tidal-extreme"),
                 Path("/etc/systemd/system/tidal-extreme.service")):
        require(not os.path.lexists(path), f"Existing {path}, use a clean target")
    require(not any(p.pw_name == host.USER for p in pwd.getpwall())
            and not any(g.gr_name == host.USER for g in grp.getgrall()), "Player account already exists")
    admin = pwd.getpwnam(args.admin)
    key = Path(admin.pw_dir) / ".ssh/authorized_keys"
    require(admin.pw_uid >= 1000 and admin.pw_dir == "/home/" + args.admin
            and args.admin in grp.getgrnam("sudo").gr_mem and key.resolve(strict=True) == key
            and key.is_file() and key.stat().st_size > 0
            and all(p.stat().st_uid == admin.pw_uid and not p.stat().st_mode & 0o022
                    for p in (key, key.parent, key.parent.parent)), "Verify local sudo and SSH key access")
    grub = Path("/boot/grub/grub.cfg")
    run("grub-script-check", grub)
    require("custom.cfg" in grub.read_text() and "next_entry" in grub.read_text()
            and "menuentry " in grub.read_text()
            and not re.search("^next_entry=.+", output("grub-editenv", grub.parent / "grubenv", "list"), re.M),
            "Review GRUB entries and pending selections")
    info, _, runtime, source = release
    packages = source["packaging/extreme/apt-packages.txt"].decode().split()
    packages += "binutils busybox initramfs-tools kmod sudo openssh-server".split()
    for package in packages:
        require(output("dpkg-query", "-W", "-f=${db:Status-Status}", package) == "installed",
                f"Missing package {package}")
    total = int(read(Path("/proc/meminfo")).splitlines()[0].split()[1]) * 1024
    sizes = output("du", "-sbx", "/usr", "/etc")
    base = sum(int(line.split()[0]) for line in sizes.splitlines())
    size = budget(total, base, shutil.disk_usage("/").free)
    config = dict(**root_disk(), admin=args.admin, listen=args.listen, writer=writer, work=work,
                  ram_mib=size, player_revision=info["player_revision"],
                  native_flac_worker_sha256=info["native_flac_worker_sha256"],
                  manifest=sha256(runtime["SHA256SUMS"]).hexdigest())
    ram_hook(config)
    return config


def create_venv(venv):
    # local-bottom checks this executable before /usr belongs to the new root.
    run("/usr/bin/python3", "-I", "-m", "venv", "--copies", "--system-site-packages", venv)


def stage_player(release, wheel_files, config):
    _, _, runtime, source = release
    host.OPT.mkdir()
    app = host.app(config)
    for name, data in runtime.items():
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
        path.chmod(BUILDER["RELEASE"]["mode"](name))
    subprocess.run(["sha256sum", "--strict", "--quiet", "-c", "SHA256SUMS"], cwd=app, check=True)
    venv = host.OPT / "venv"
    create_venv(venv)
    py = venv / "bin/python"
    with tempfile.TemporaryDirectory(dir="/var/tmp") as work:
        lock = Path(work) / "requirements.lock"
        lock.write_bytes(source["packaging/python-bundle-requirements.lock"])
        for name, data in wheel_files.items():
            (Path(work) / name).write_bytes(data)
        run(py, "-I", "-m", "pip", "--isolated", "install", "--no-index", "--no-cache-dir",
            "--find-links", work, "--only-binary=:all:", "--no-deps", "--ignore-installed", "-r", lock)
    run(py, "-I", "-m", "pip", "--isolated", "check")
    for codec in ("faad", "qtdemux"):
        output("gst-inspect-1.0", codec)
    run(py, "-IB", "-c", """import ctypes, gi, sys, tidalapi
from pathlib import Path
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
app = Path(sys.argv[1])
core = ctypes.CDLL(str(app / "src_rust/rust_audio_core/target/release/librust_audio_core.so"))
for name in (app / "PCM_ABI").read_text().split() + ["rac_session_new_interactive", "rac_transfer_fetch_progress"]:
    getattr(core, name)
""", app)


def prepare(config, release, wheel_files):
    os.umask(0o022)
    stage_kernel(BUILDER["ROOT"] / "inputs", BOOT, config)
    stage_player(release, wheel_files, config)
    host.DISK.mkdir(mode=0o700)
    cache = host.DISK / "cache"
    cache.mkdir(mode=0o700)
    root = host.DISK / "overlay"
    overlay(root, config)
    run("useradd", "--system", "--user-group", "--no-create-home", "--home-dir", host.HOME,
        "--shell", "/usr/sbin/nologin", host.USER)
    state = root / host.HOME.relative_to("/")
    state.chmod(0o700)
    run("chown", "-R", "tidal-extreme:tidal-extreme", state, cache)
    units = root / "etc/systemd/system"
    run("systemd-analyze", "verify", *sorted(units.iterdir()))
    require(shutil.disk_usage("/").free >= 20 * host.GIB, "Insufficient remaining space")
    for mode in ("trial", "daily"):
        path = BOOT / f"{mode}.cfg"
        path.write_text(menu(config, mode))
        run("grub-script-check", path)
    names = ("vmlinuz", "initrd", "trial.cfg", "daily.cfg")
    (BOOT / "SHA256SUMS").write_bytes(BUILDER["RELEASE"]["sums"]({n: (BOOT / n).read_bytes() for n in names}))


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kit-pin", required=True)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--listen", required=True)
    parser.add_argument("--audio-cpu", default="0")
    parser.add_argument("--work-cpus", default="1")
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--wheel-pin")
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.wheels) != bool(args.wheel_pin) or (args.prepare and not args.wheels):
        parser.error("Supply both --wheels and --wheel-pin before preparation")
    return args


def main():
    args = arguments(sys.argv[1:])
    release = BUILDER["verify_kit"](args.kit_pin)
    files = wheels(args.wheels, args.wheel_pin) if args.wheels else None
    config = preflight(args, release)
    print(json.dumps(dict(**config, boot_verified=False, playback_verified=False)))
    if args.prepare:
        prepare(config, release, files)
        print("Staged only. Check /boot/extreme-public/SHA256SUMS. GRUB selection is unchanged.")
    else:
        print("Checks only. No system changes requested.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Stopped. Do not boot incomplete output. {error}")
