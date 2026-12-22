# Will my hardware work?

[Home](../README.md) · [Preview 2 installation](../INSTALL.md) · [Detailed preflight schema / 繁體中文](DAC-PREFLIGHT.md)

**Check the USB path before installing anything.** The current L3 driver targets a specific device profile. You can read the code, discuss the design and report a mismatch without booting a custom kernel.

| Hardware or environment | Evidence |
| --- | --- |
| Dual-core Intel N4505 NUC → HS02 → Topping D90SE | Playback observed on the reference system with about 11.43 GiB visible RAM |
| Same model name, different USB port, controller or firmware | Must be checked again. A required field that differs blocks this path |
| Another Intel NUC, another DAC, or 8 GB RAM | No general compatibility claim. Other DAC profiles are unsupported by this L3 build |
| VM or a clean Debian installation | Useful for offline checks. A fresh physical install, cold boot and recovery have not been validated end to end |

## Read-only inventory

If you already run Linux, these commands can rule out obvious mismatches. They do not install packages or load drivers. Some require pciutils or usbutils. Keep raw output local.

```sh
lscpu -e=CPU,CORE,SOCKET
lspci -Dnn -s 0000:00:14.0
lsusb -d 152a:8750
lsusb -t
cat /proc/asound/cards
```

| Gate | Required on this build |
| --- | --- |
| Controller | Intel `8086:4ded` revision 01 at `0000:00:14.0` |
| Topology | USB High Speed, 480 Mb/s, first tier on root port 5 of that controller. Follow the logical tree even with an isolator |
| DAC | `152a:8750` revision `0188`, matching device and both configuration descriptors |
| Playback interface | Interface 1, alternate setting 1, stereo S32_LE. OUT 01 every 125 µs, feedback IN 81 every 1 ms, four bytes |
| Kernel | Matching real-time kernel ABI and loaded xHCI / USB audio build IDs, valid DMA and IOMMU conditions |
| FLAC trial | Stereo 16- or 24-bit source at 44.1, 48, 88.2, 96, 176.4 or 192 kHz |

Inspect the target DAC's **Playback** section in its own `/proc/asound/cardN/streamM`. Keep altsettings separate. Format support on a capture endpoint does not count. Check the profile in [hs_hcd.h](../drivers/l3/drivers/usb/host/hs_hcd.h). The short inventory alone cannot verify descriptors, active modules, DMA mappings or sound.

## Optional offline snapshot check

The [checker](../tools/dac_preflight.py) reads a local JSON snapshot, not live hardware. This [example file](dac-example.json) uses synthetic data. See the [field reference in Chinese](DAC-PREFLIGHT.md). Never use its flags as proof for your device. The example can be run from the Git root with Python 3.10 or newer.

```sh
python3 -B tools/dac_preflight.py --snapshot docs/dac-example.json --device dac-1
```

Expect 44.1 kHz to be unsupported, 48 kHz to be pending playback and 192 kHz to be unknown. For a real assessment, supply your own local file with the snapshot argument. Use an anonymous device label. Enter a boolean only when you have the evidence. Use null or omit unknown flags. Confirm the running kernel and both loaded build IDs, the physical profile and path, service permissions, whether the substream is busy and the player format for each requested source. A file on disk does not establish which module is loaded.

- **unsupported** means this combination failed a check. Stop here.
- **unknown** means evidence is missing. Investigate before proceeding.
- **pending_playback** means static checks permit a trial. You still need to [verify playback and release](../INSTALL.md#check-playback).

Please [report a result](https://github.com/ga815647/tidal-extreme-public/issues/new?template=hardware.yml) even if you only reached inventory. Share a short sanitized summary, never a full dump.
