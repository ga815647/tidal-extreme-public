"""Run only for one player start/stop, never as a background monitor."""

from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host  # noqa: E402
from host import HOME, RUN, output, read, require  # noqa: E402

MARKER = RUN / "confirmed"


def boot_check(config, args, kernel, root, realtime, swaps):
    require(kernel == host.KERNEL and root == "tmpfs" and realtime == "1" and not swaps,
            "Expected RT kernel and unswapped RAM root")
    expected = dict(nuc_l3_trial=host.TRIAL, nuc_ram_daily="1", nuc_preview_050="1",
                    nuc_usb_profile="std1x1", root="UUID=" + config["uuid"],
                    isolcpus=f"domain,{config['writer']}", nohz_full=str(config["writer"]))
    for key, value in expected.items():
        require([arg for arg in args if arg.partition("=")[0] == key] == [key + "=" + value],
                f"Wrong or ambiguous boot argument {key}")
    modes = [arg for arg in args if arg.partition("=")[0] == "extreme_mode"]
    require(modes in (["extreme_mode=trial"], ["extreme_mode=daily"]), "Unexpected boot mode")


def rt_state(path, version):
    try:
        return read(path)
    except FileNotFoundError:
        return "1" if "PREEMPT_RT" in version.split() else "0"


def preflight(config, apply):
    boot_check(config, read(Path("/proc/cmdline")).split(), os.uname().release,
               output("findmnt", "-nro", "FSTYPE", "-M", "/"), rt_state(Path("/sys/kernel/realtime"), os.uname().version),
               read(Path("/proc/swaps")).splitlines()[1:])
    require(not any(os.path.lexists(RUN / name) for name in ("rolling-back", "rollback-next")),
            "Rollback pending")
    require(all((RUN / name).is_socket() for name in ("account.sock", "cache.sock", "playback-freeze.sock")),
            "Missing host socket")
    require(not (RUN / "private/backing").is_mount() and not (RUN / "audio").is_mount(),
            "Disk not released")
    app = host.app(config)
    require(read(app / "REVISION") == config["player_revision"]
            and sha256((app / "SHA256SUMS").read_bytes()).hexdigest() == config["manifest"],
            "Player candidate changed")
    host.physical_host()
    host.local_network(config["listen"])
    host.loaded_modules()
    host.dac()
    writer = config["writer"]
    require(host.cpulist(read(Path("/sys/devices/system/cpu/isolated"))) == {writer},
            "Wrong isolated core")
    if apply:
        require(not output("ss", "-H", "-ltn", "sport", "=", ":8081"), "Port 8081 is in use")
    host.irq_policy(host.PCI, writer, apply)


def command(config, card, state):
    device = f"hw:{card},0"
    path = state / "audio_output.json"
    expected = dict(alsa_driver="alsa_mmap", alsa_device=device, dac_name="D90SE")
    if not path.exists():
        with path.open("x") as stream:
            json.dump(expected, stream)
    require(json.loads(path.read_bytes()) == expected, "Saved audio selection is not this D90SE")
    return [sys.executable, "-IBu", str(host.app(config) / "src/main_headless.py"),
            "--host", config["listen"], "--port", "8081", "--alsa-driver", "alsa_mmap",
            "--alsa-device", device]


def launch(config):
    work = os.sched_getaffinity(0)
    writer = config["writer"]
    require(sorted(work) == config["work"] and os.environ["SROVA_PREPARED_PCM_CPU"] == str(writer),
            "Player CPU policy changed")
    # Verify an unprivileged writer can expand the service affinity within the cpuset.
    os.sched_setaffinity(0, {writer})
    require(os.sched_getaffinity(0) == {writer}, "Writer CPU unavailable")
    os.sched_setaffinity(0, work)
    host.roles(str(writer), ",".join(map(str, work)), work | {writer})
    card = host.dac()
    require(os.access(f"/dev/snd/pcmC{card}D0p", os.R_OK | os.W_OK), "PCM inaccessible")
    args = command(config, card, HOME / ".config/hiresti")
    os.execv(args[0], args)


def check_status(state):
    require(state.get("session_host") is True and state.get("playing") is False
            and state.get("session_settings") == 1 and type(state.get("logged_in")) is bool
            and (not state["logged_in"] or state.get("dash_width") == 4), "Unexpected player state")


def confirm(config):
    # Bounded startup wait. No requests after the service becomes ready.
    deadline = time.monotonic() + 60
    while True:
        connection = http.client.HTTPConnection(config["listen"], 8081, timeout=3)
        try:
            connection.request("GET", "/status")
            response = connection.getresponse()
            require(response.status == 200, "Local status unavailable")
            check_status(json.loads(response.read(1 << 20)))
            break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.5)
        finally:
            connection.close()
    pid = int(output("systemctl", "show", "-P", "MainPID", "tidal-extreme.service"))
    proc = Path("/proc") / str(pid)
    app = host.app(config)
    core = app / "src_rust/rust_audio_core/target/release/librust_audio_core.so"
    require(pid > 1 and (proc / "cwd").resolve(strict=True) == app
            and any(line.endswith(" " + str(core)) for line in (proc / "maps").read_text().splitlines())
            and sorted(os.sched_getaffinity(pid)) == config["work"]
            and f"pid={pid}," in output("ss", "-H", "-ltnp", "sport", "=", ":8081"),
            "Live player identity or affinity mismatch")
    preflight(config, False)
    with MARKER.open("x") as stream:
        stream.write(config["player_revision"] + "\n")


def main():
    action, = sys.argv[1:]
    config = json.loads(host.CONFIG.read_text())
    if action == "preflight":
        MARKER.unlink(missing_ok=True)
        preflight(config, True)
    elif action == "confirm":
        confirm(config)
    elif action == "launch":
        launch(config)
    elif action == "cleanup":
        MARKER.unlink(missing_ok=True)
        from storage import serve
        serve("close")
    else:
        raise ValueError("Unknown action")


if __name__ == "__main__":
    main()
