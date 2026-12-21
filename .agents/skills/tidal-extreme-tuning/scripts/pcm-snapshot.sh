#!/bin/sh
# Read one snapshot of each ALSA playback substream and its USB controller.

show_controller() {
    device_path=$1
    while [ -n "$device_path" ] && [ "$device_path" != / ]; do
        case ${device_path##*/} in
            usb[0-9]*)
                controller=${device_path%/*}
                printf 'USB controller: %s\n' "$controller"
                if [ -d "$controller/msi_irqs" ]; then
                    for vector in "$controller"/msi_irqs/*; do
                        [ -e "$vector" ] && show_irq "${vector##*/}"
                    done
                elif [ -r "$controller/irq" ]; then
                    read -r irq < "$controller/irq" && show_irq "$irq"
                fi
                return
                ;;
        esac
        device_path=${device_path%/*}
    done
}

show_irq() {
    affinity=/proc/irq/$1/effective_affinity_list
    printf 'IRQ %s' "$1"
    if [ -r "$affinity" ]; then
        printf ' effective CPUs: '
        cat "$affinity"
    else
        printf '\n'
    fi
}

found=0
for card in /proc/asound/card[0-9]*; do
    [ -d "$card" ] || continue
    for pcm in "$card"/pcm*p/sub*; do
        [ -r "$pcm/hw_params" ] || continue
        found=1
        printf '\n%s (%s)\n' "$pcm" "$(cat "$card/id" 2>/dev/null)"
        device=$(readlink -f "/sys/class/sound/${card##*/}/device") || device=
        if [ -n "$device" ] && [ -e "$device" ]; then
            printf 'Device: %s\n' "$device"
            show_controller "$device"
        fi
        cat "$pcm/hw_params"
        [ ! -r "$pcm/status" ] || cat "$pcm/status"
    done
done
if [ "$found" -eq 0 ]; then
    printf 'No readable ALSA playback substreams found under /proc/asound.\n' >&2
    exit 1
fi
