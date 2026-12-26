# TIDAL Extreme

[繁體中文](README.zh-TW.md) · [Design](docs/DESIGN-PHILOSOPHY.md) · [Measurements](docs/MEASUREMENTS.md) · [Discussions](https://github.com/ga815647/tidal-extreme-public/discussions)

A spare dual-core Intel NUC, one USB DAC and one question. **If the whole track is already in RAM, how little work can the host do between USB packets?**

Extreme is an experimental TIDAL player for a dedicated Debian 13 amd64 machine. Pick a track from your phone. The NUC prepares the entire track before playback, maps the PCM pages for DMA, then queues **one audio packet at a time**. This costs RAM and some startup time. Once playback starts, the current track no longer depends on the network or FLAC decoder.

> [!IMPORTANT]
> **Hardware-specific beta.** The L3 driver checks the USB controller, physical port and DAC descriptors. A matching CPU or DAC name alone is insufficient. [Check your hardware](docs/COMPATIBILITY.md) before changing any disks or boot settings.
>
> **Exclusive USB output at fixed 100% digital volume.** Use a DAC, preamp or amplifier with its own volume control. Keep the existing mute and volume settings during installation.

**TIDAL only.** Bring your own subscription. There is no local library, Spotify or Qobuz playback. The 0.8.1 remote uses Rust and WebAssembly. Choose **English** or **繁體中文** in **Settings → Language**. The remote follows the browser language on first use and remembers your choice. Switching languages reloads the page while playback continues.

**Public releases stop at 0.8.1.** Use the tagged source and matching installation kit. Further public updates will depend on demand.

## Where to start

| I want to… | Start here |
| --- | --- |
| Understand the two CPU cores and the USB queue | [Design choices](docs/DESIGN-PHILOSOPHY.md) · [Inside the driver](docs/ARCHITECTURE.en.md) |
| Check the numbers | [Measurements by version](docs/MEASUREMENTS.md) · [Experiments that changed the design](docs/EXPERIMENTS.md) |
| Try the reference setup | [Compatibility](docs/COMPATIBILITY.md) → [0.8.1 install, playback and recovery](INSTALL.md) |
| Read or rebuild the code | [Source map](docs/ARCHITECTURE.en.md#source-map) · [Build from Git](REBUILD.md#starting-from-git) · [Verification workflow](.github/workflows/verify-public.yml) |
| Ask a question or suggest a change | [FAQ](docs/FAQ.md) · [How to contribute](CONTRIBUTING.md) · [Open a discussion](https://github.com/ga815647/tidal-extreme-public/discussions) |

## What changed in the USB driver?

The earlier 1×1 implementation returned each completed request to the Linux USB audio driver. L3 handles the next submission inside the xHCI completion path. Audio OUT and rate feedback IN each reuse a separate slot. ALSA still opens and configures the device.

![Earlier and L3 control flow, from OUT completion to the next doorbell. Both paths read the same pre-mapped PCM.](docs/images/xhci-refill.png)

[Full playback diagram](docs/images/l3-path.svg) · [xHCI completion handler](drivers/l3/drivers/usb/host/hs_hcd.h) · [Packet sizing and feedback](drivers/l3/drivers/usb/host/hs_flow.h)

## Which version?

| Version | What it contains |
| --- | --- |
| [0.8.1](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.8.1) | Bilingual Rust web remote, per-tab sorting and pending queue view. Download the Debian tar under **Assets**. |
| [Preview 2 · v0.7.0-preview.2](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.2) | Bilingual remote, TIDAL-only player and 13-wheel lock. Get the Debian tar under **Assets**. |
| [Beta 1 · v0.7.0-preview.1](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) | Hardware-specific prerelease. Get the Debian installation tar under **Assets**. Use the [archived instructions](https://github.com/ga815647/tidal-extreme-public/blob/74bc2855ffde46e3a848e74dc6cc93dbec4778f7/INSTALL.md) and 17-wheel lock. |

Playback has been observed on the N4505 NUC → HS02 → D90SE reference setup. The clean Debian install procedure has been assembled offline. Cold boot, persistence and recovery on a fresh machine remain unverified. The 96-hour test on the earlier candidate does not certify 0.8.1. [Build checks](https://github.com/ga815647/tidal-extreme-public/actions/workflows/verify-public.yml) cover packaging and synthetic cases only.

## Credits and scope

Extreme started as a modification of [SROVA](https://github.com/srova-music/player), which itself grew out of [hiresTI Music Player](https://github.com/yelanxin/hiresTI). Thanks to both projects. The experiments here focus on whole-track decoding, Source Pages, CPU assignment and the single-slot USB driver.

[Player license · GPLv3](LICENSE) · [Linux drivers · GPLv2](drivers/l3/COPYING) · [Third-party notices](NOTICE.md) · [Licenses](licenses/)

Independent project, unaffiliated with TIDAL. You need your own subscription. Extreme uses a custom playback path. The [TIDAL developer overview](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview) describes the official Player module. Separate authorization for this implementation has not been confirmed. Review the [service terms](https://tidal.com/terms) and consider account risk before use. No music or accounts are distributed.
