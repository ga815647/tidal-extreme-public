# Preview 2 on a dedicated Debian 13 host

[Home](README.md) · [繁體中文](INSTALL.zh-TW.md) · [Compatibility](docs/COMPATIBILITY.md) · [Report a result](CONTRIBUTING.md)

This guide covers **v0.7.0-preview.2** on physical amd64 hardware. There is no bootable Extreme image. Debian boots first, then the verified kit prepares a separate RAM boot option. The reference machine has played music. A fresh installation has only been assembled offline. Cold boot, persistence and rollback on a clean system remain unverified.

> [!WARNING]
> **Exclusive USB DAC output, fixed at 100% digital volume.** Make sure you can control listening volume downstream before playback. Keep the current volume and mute settings during setup. The player retains its warning and ten-second countdown.

## Before making changes

1. [Inventory your hardware first](docs/COMPATIBILITY.md). Stop on a mismatch or missing evidence. The installer also stops if Secure Boot is enabled or its state is unknown. Do not erase a PC just to see whether the DAC is detected.
2. Back up the host and confirm that you have local recovery access. Have a monitor, keyboard and rescue USB available. Keep the original Debian entry as the default.
3. For a new dedicated host, use the [Debian 13 amd64 netinst installer](https://www.debian.org/distrib/netinst). [Verify the image](https://www.debian.org/CD/verify) before [writing the installer USB](https://www.debian.org/releases/trixie/amd64/ch04s03.en.html). Writing the image erases that USB drive. Check the destination disk model and capacity before installation.
4. Use plain ext4 on an internal eMMC, SATA or NVMe drive. Keep `/boot` on the root filesystem. EFI may be separate. This kit does not support LVM, RAID, encrypted root or a separate boot partition. Install GRUB, SSH server and standard system utilities without a desktop.
5. Remove the installer USB and boot Debian. Check local login, sudo, SSH public-key access and time synchronization. Use wired networking and a stable private IPv4 address. Allow at least 22 GiB free disk space before preparation. Memory requirements depend on the installed system.

<a id="下載和驗包"></a>
## Verify and extract

Download **extreme-0.7.0-preview.2-debian13-amd64.tar** under [Preview 2 release assets](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.2). It includes the player, L3 sources, kernel, headers, modules, host tools and guides. The separate Linux source archive is for rebuilding. GitHub's automatic source archives do not contain the installation kit.

Run the following in a dedicated shell as an ordinary user on Debian 13 with Python 3.13. Start in the directory containing the download. This block checks and extracts files into temporary directories. It does not install the system. Stop if any check fails.

First copy the three checksum assignments (`TAR_PIN`, `KIT_PIN`, `PIN`) from the Preview 2 release notes into the same shell. Keep them independent of the downloaded tar.

```sh
set -eu
test "${#TAR_PIN}" -eq 64
test "${#KIT_PIN}" -eq 64
test "${#PIN}" -eq 64
FILE=extreme-0.7.0-preview.2-debian13-amd64.tar
printf '%s  %s\n' "$TAR_PIN" "$FILE" | sha256sum -c -
WORK=$(mktemp -d)
tar -xf "$FILE" -C "$WORK"
KIT="$WORK/kit"
P="$KIT/public"
H=packaging/extreme/reference-host
cd "$KIT"
test "$(sha256sum SHA256SUMS | cut -d' ' -f1)" = "$KIT_PIN"
sha256sum --strict --quiet -c SHA256SUMS
python3 -IB "$H/build.py" --verify "$KIT_PIN"
D=$(mktemp -d)
S="$D/stage"
python3 -IB .agents/skills/tidal-extreme-tuning/scripts/debian13.py "$P" --sha256 "$PIN" --prepare "$S"
SRC="$S/source"
REV=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["player_revision"])' "$P/RELEASE.json")
APP="$S/nuc-candidate-$(printf %.7s "$REV")"
test "$REV" = d118dc207e0d50c56d41a4d86001030575e9c4c3
test "$(cat "$APP/REVISION")" = "$REV"
(cd "$APP" && sha256sum --strict --quiet -c SHA256SUMS)
(cd "$SRC" && sha256sum --strict --quiet -c SHA256SUMS)
printf '%s\n' "$KIT/$H/README.md" "$SRC/.agents/skills/tidal-extreme-tuning/references/debian13.md"
```

## Prepare a single trial boot

Keep the shell variables above. Read the two files printed by the verification step. They describe the exact kit and contain the host commands. The bundled host notes are in Traditional Chinese. The remote supports English and Traditional Chinese under **Settings → Language**. **Use only the Preview 2 files from the verified kit.** Beta 1 uses different tools and dependencies.

1. **Inventory.** The first file, `$KIT/$H/README.md`, covers host setup and rollback. In the second file, `debian13.md`, follow sections 1–2 for inventory. Section 3 was covered above. A standalone player marked `boot_ready=false` cannot boot by itself.
2. **Dependencies.** Review the package simulation in section 4 against the host guide. Use trusted Debian and Python package sources or verified offline materials. Build all **13 wheels** from the bundled lock into a clean `WHEELS="$D/wheels"` directory. Generate the manifest as documented and save its trusted `WHEEL_PIN`. Before sudo, put the verified kit and wheels in protected directories writable only by the administrator. Update the absolute paths and recheck their contents and hashes.
3. **Host checks.** Set `ADMIN` and `LAN` to the real administrator and the host's reserved private IPv4. Run the kit's `target.py` **without** `--prepare` first. Inspect the report, physical CPU topology and disk identity. The reference split uses CPU 0 for audio and CPU 1 for other work. Never share a physical core between the groups.
4. **Write the candidate.** Only after verifying backups, the existing GRUB configuration and the recovery plan, use the matching host guide. Unlike the extraction command above, **target.py --prepare writes to the host**. Do not install a second player. If interrupted, inventory what already exists before doing anything further.
5. **Boot once.** Follow the kit's one-time GRUB procedure at the machine. Preserve the Debian default and the original menu files. If a custom menu already exists, do not overwrite it. Verify the RAM root, kernel, loaded module pair, disk state, SSH and service configuration. The trial does not start playback automatically. Follow the bundled guide to start the service and use section 7 of the player notes for the test.

## Check playback

On a phone on the same trusted LAN, open `http://<host-LAN-IPv4>:8081/` and use your own TIDAL subscription. Do not forward this port to the internet. The phone controls the NUC. It does not receive the audio. Check the player version, DAC selection and L3 readiness.

As an ordinary user, work in the verified Preview 2 source directory (`$SRC` from extraction, or its verified equivalent after reboot). Restore your shell variables after reboot. Check the listening address and actual ALSA device.

```sh
ss -ltn
tool=.agents/skills/tidal-extreme-tuning/scripts
sh "$tool/pcm-snapshot.sh"
```

Identify the playback substream. It should start at `closed`. A missing, busy or unreadable device needs investigation. Select a known 16- or 24-bit stereo FLAC, wait for the correct track to start, then repeat the snapshot. Expect `RUNNING`, the correct owner, two channels, `S32_LE` and the original rate. The 32-bit container is separate from the source bit depth.

Replace `hw:2,0` with the actual device. Set `LAN` to the verified host listener address. Omit `--host "$LAN"` for the default loopback listener. Keep the same track playing without seeking or restarting.

```sh
python3 -IB "$tool/playback-evidence.py" --host "$LAN" --device 'hw:2,0' --samples 3 --interval 2
```

Inspect the JSON even if the exit code is zero. Preview 2 can exit successfully on a stall. All three samples must show the same target and generation, FLAC, `actual=source-pages`, known completion, matching source/output rate and effective bit depth, and increasing completed frames. Both windows must report `device_checked=true` and `result=advancing`.

Preview 2 includes [verify_playback.py](tools/verify_playback.py). Run it from the verified source tree with the same host and device arguments. A PASS covers advancing frames. Neither tool proves audible output, one-packet depth or long-term stability.

## Stop and return to Debian

1. Wait for track selection to finish. Open Settings → Audio storage (設定 → 進階音訊儲存), choose **停止播放以調整容量** (Stop playback to adjust limits) and confirm. Return to settings without saving changes. Pausing alone holds the resources.
2. Repeat the PCM snapshot. The same substream must return to `closed` with hardware parameters released. A disappeared device is inconclusive. If still busy, consult the matching host guide. Do not force module removal.
3. Select the original Debian entry locally. If access is lost, use the local GRUB menu or the rescue USB. Check the original disk, boot default and any pending one-time selection against your backup.
4. Follow the **trial** withdrawal instructions in the kit if you only staged a trial. Verify the trial menu against the installed file before withdrawing it. The daily-default procedure is separate. Keep existing unrelated GRUB entries intact. Verify a cold boot back into Debian before considering cleanup of any newly installed files. Preserve private user data.

[Rebuild notes](REBUILD.md) · [Compatibility reports](CONTRIBUTING.md)
