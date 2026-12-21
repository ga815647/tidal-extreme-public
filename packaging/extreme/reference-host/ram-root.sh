#!/bin/sh
# Debian initramfs-tools local-bottom, before init-bottom moves /dev.
[ "${1:-}" != prereqs ] || exit 0
set -eu
. /scripts/functions
trap 'while :; do panic "Extreme RAM setup failed. Select the original Debian entry."; done' EXIT
old=${rootmnt:?}
ram=/extreme-ram
admin=@ADMIN@
test "$(uname -r)" = @KERNEL@
dev=$(awk -v m="$old" '$2 == m && $3 == "ext4" {print $1}' /proc/mounts)
test "$dev" -ef /dev/disk/by-uuid/@UUID@
case " $(cat /proc/cmdline) " in
    *" extreme_mode=trial "*) daily=no ;;
    *" extreme_mode=daily "*) daily=yes ;;
    *) exit 1 ;;
esac

mkdir "$ram"
mount -t tmpfs -o mode=0755,noswap,size=@SIZE@M tmpfs "$ram"
cd "$ram"
mkdir boot dev home mnt opt proc run sys tmp var var/cache var/lib var/log var/tmp
mkdir -m 0700 root
chmod 1777 tmp var/tmp
ln -s /run var/run
ln -s /run/lock var/lock
# Same machine only. Never put SSH material or account data in the initrd.
cp -a "$old"/bin "$old"/sbin "$old"/lib "$old"/lib64 "$old"/usr "$old"/etc .
cp -a "$old/opt/tidal-extreme" opt/
for dir in dhcp dhcpcd ifupdown dbus systemd; do
    if [ -d "$old/var/lib/$dir" ]; then cp -a "$old/var/lib/$dir" var/lib/; fi
done
mkdir -m 0700 "home/$admin" "home/$admin/.ssh"
cp "$old/home/$admin/.ssh/authorized_keys" "home/$admin/.ssh/"
chmod 0600 "home/$admin/.ssh/authorized_keys"
chown -R "$(stat -c %u:%g "$old/home/$admin")" "home/$admin"

store="$old/var/lib/extreme-host"
cp -a "$store/overlay/." .
state=var/lib/tidal-extreme/.config/hiresti
if [ -f "$store/hiresti_token.json" ]; then
    cp "$store/hiresti_token.json" "$state/"
    chmod 0600 "$state/hiresti_token.json"
    chown "$(stat -c %u:%g "$state")" "$state/hiresti_token.json"
fi
: > etc/fstab
for unit in irqbalance.service grub-common.service apt-daily.timer apt-daily-upgrade.timer \
            fstrim.timer e2scrub_all.timer e2scrub_reap.service; do
    ln -sf /dev/null "etc/systemd/system/$unit"
done
if [ "$daily" = yes ]; then
    mkdir -p etc/systemd/system/multi-user.target.wants
    ln -s ../tidal-extreme.service etc/systemd/system/multi-user.target.wants/
fi
test -x usr/lib/systemd/systemd
test -x opt/tidal-extreme/venv/bin/python
test -f etc/tidal-extreme/host.json
cd /
umount "$old"
mount -n -o move "$ram" "$old"
trap - EXIT
