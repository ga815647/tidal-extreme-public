#!/bin/sh
# Read host capabilities and service state. Run on the Linux playback host.

usage() {
    printf 'Usage: sh %s [player-process-or-thread-id]\n' "$0"
}

case ${1-} in
    -h|--help) usage; exit 0 ;;
    *[!0-9]*) usage >&2; exit 2 ;;
esac
if [ "$#" -gt 1 ] || [ "${1-}" = 0 ]; then
    usage >&2
    exit 2
fi
if [ "$(uname -s)" != Linux ]; then
    printf 'Run this on the Linux playback host.\n' >&2
    exit 2
fi

run() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf '%s is unavailable.\n' "$1"
    elif ! "$@"; then
        printf '%s did not supply all requested fields.\n' "$1"
    fi
}

field() {
    if [ -r "$2" ] && IFS= read -r value < "$2"; then
        printf '%s=%s\n' "$1" "$value"
    else
        printf '%s=unavailable\n' "$1"
    fi
}

printf '\n[Kernel and CPU]\n'
uname -srmv
[ ! -r /etc/os-release ] || grep '^PRETTY_NAME=' /etc/os-release
field realtime /sys/kernel/realtime
field online_cpus /sys/devices/system/cpu/online
run grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
pid=${1:-$$}
if [ -r "/proc/$pid/status" ]; then
    printf 'Allowed CPUs for PID or TID %s\n' "$pid"
    grep '^Cpus_allowed_list:' "/proc/$pid/status" || printf 'Allowed CPUs are unavailable.\n'
else
    printf 'Allowed CPUs for PID or TID %s are unavailable.\n' "$pid"
fi
run lscpu -e=CPU,CORE,SOCKET,NODE,ONLINE
field unbound_workqueue /sys/devices/virtual/workqueue/cpumask
found_policy=no
for policy in /sys/devices/system/cpu/cpufreq/policy*; do
    [ -d "$policy" ] || continue
    found_policy=yes
    printf '%s\n' "${policy##*/}"
    field affected_cpus "$policy/affected_cpus"
    field scaling_driver "$policy/scaling_driver"
    field scaling_governor "$policy/scaling_governor"
    field available_governors "$policy/scaling_available_governors"
done
[ "$found_policy" = yes ] || printf 'No CPU frequency policy is visible.\n'

printf '\n[Storage and network]\n'
run findmnt -no SOURCE,FSTYPE /
run lsblk -o NAME,TYPE,FSTYPE,TRAN,MOUNTPOINT
if command -v ip >/dev/null 2>&1; then
    printf 'Interfaces and link state\n'
    ip -brief link | awk '{print $1, $2}'
    printf 'Interfaces with a default route\n'
    for family in -4 -6; do
        ip "$family" route show default | awk '{for (i=1; i<NF; i++) if ($i == "dev") print $(i+1)}'
    done | sort -u
else
    printf 'ip is unavailable. Check the active network manually.\n'
fi

printf '\n[ALSA playback and USB IRQ]\n'
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
sh "$script_dir/pcm-snapshot.sh" || printf 'ALSA details are unavailable. Check the playback host and device.\n'

for param in source_pages_packets_per_urb source_pages_urb_cap source_pages_batch_packets \
    source_pages_average_feedback source_pages_premap_mib dma_roll_d90se; do
    field "$param" "/sys/module/snd_usb_audio/parameters/$param"
done

printf '\n[System services and timers]\n'
field pid1 /proc/1/comm
if [ "$(cat /proc/1/comm 2>/dev/null)" != systemd ] || ! command -v systemctl >/dev/null 2>&1 ||
   ! systemctl show -p Version --value >/dev/null 2>&1; then
    printf 'Systemd manager unavailable. Inspect the host init system separately.\n'
    exit 0
fi
run systemctl list-units --type=service --state=running --no-pager
run systemctl list-timers --all --no-pager
run systemctl show --no-pager -p Id -p LoadState -p ActiveState -p UnitFileState -p TriggeredBy \
    cron.service man-db.timer e2scrub_all.timer bluetooth.service \
    avahi-daemon.service avahi-daemon.socket cups.service cups.socket ModemManager.service \
    systemd-tmpfiles-clean.timer dpkg-db-backup.timer apt-daily.timer apt-daily-upgrade.timer \
    fstrim.timer logrotate.timer
if systemctl --user show -p Version --value >/dev/null 2>&1; then
    printf '\n[Audio services for the current user]\n'
    run systemctl --user show --no-pager -p Id -p LoadState -p ActiveState -p UnitFileState -p TriggeredBy \
        pipewire.service pipewire.socket pipewire-pulse.service pipewire-pulse.socket wireplumber.service
else
    printf 'Current user systemd manager unavailable. Check the actual desktop or audio account separately.\n'
fi
