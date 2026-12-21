# Extreme

**Beta 1 · `0.7.0-preview.1`**　[繁體中文](README.md) · [Hardware and installation](INSTALL.md) · [Release assets](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) · [Build instructions](REBUILD.md#starting-from-git)

Extreme is an experimental TIDAL player for a dedicated Debian 13 amd64 host. The host decodes a complete track into a sealed PCM `memfd` before playback. The xHCI controller then reads the original pages by DMA. This increases memory use and can delay startup. Once playback starts, the current track no longer depends on network or decoder throughput.

**Exclusive USB DAC output is fixed at 100% digital volume. Verify volume control on the DAC, preamplifier or amplifier before playback.**

## Playback architecture

![FLAC playback through Source Pages. Dashed lines carry control and completion events, solid lines carry audio, and dotted lines carry explicit DAC feedback.](docs/images/l3-path.svg)

The reference path stores interleaved stereo samples in 32-bit containers at the source rate. Four minutes at 44.1 kHz occupy about 80.75 MiB. The L3 driver independently limits USB OUT to **1×1**, one outstanding transfer containing one packet. A separate IN transfer receives four bytes of rate feedback. Each endpoint can refill on its own completion. Host queue depth alone cannot establish DAC buffer occupancy or end-to-end latency.

[Session and queue](docs/ARCHITECTURE.md) · [FLAC worker](src_rust/native_flac_worker/main.rs) · [Rust output](src_rust/rust_audio_core/src/pcm_direct.rs) · [L3 drivers](drivers/l3/) · [DMA windows, TDs and Q16 feedback](docs/ENGINEERING.md) · [Design and measurement limits](docs/PLAYBACK-DESIGN.md)

## Compatibility and validation

The reference system uses a dual-core Intel N4505 NUC, an HS02 and a D90SE. L3 checks for Intel `8086:4ded` rev 01 at `0000:00:14.0`, a direct connection on root port 5 and matching `152a:8750` rev 0188 descriptors. The CPU model alone does not establish compatibility. See the [hardware requirements](INSTALL.md#先確認手邊的設備) and [DAC preflight](docs/DAC-PREFLIGHT.md).

| Scope | Evidence |
| --- | --- |
| Reference playback | Tested 44.1, 48, 96 and 192 kHz, track changes, queue insertion and append, stop and rollback within a single RAM boot. |
| Long-duration playback | Testing in progress. Complete results pending. |
| Clean Debian 13 installation | Offline assembly and checks only. Hardware validation of cold boot, playback and rollback remains pending. |
| Offline rebuild | The runtime archive rebuilt on Debian 13 with Rust 1.93.1 matched the release SHA-256. |

## Installation and builds

- **Reference host.** Follow the [installation guide](INSTALL.md) for the [Debian release tar](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1). It contains the runtime, full player source and L3 source. The kernel source is a separate asset. GitHub’s generated tag archives omit the installation kit.
- **Reproduce Beta 1.** After [verification and extraction](INSTALL.md#下載和驗包), run `cd "$SRC"` in the same shell and follow [Player](REBUILD.md#player). Preserve the original checksums and `vendor/`.
- **Build from Git.** Use the verified archive’s `vendor/` with [Starting from Git](REBUILD.md#starting-from-git). For the drivers, prepare the [kernel build tree](packaging/extreme/kernel-source/README.md) before [building L3 modules](REBUILD.md#l3-module-sources).

[Existing RAM host and rollback](docs/INSTALL.md#回退) · [Release provenance](RELEASE_PROVENANCE.md) · [Changelog](CHANGELOG.md) · [DAC compatibility report](.github/ISSUE_TEMPLATE/dac_compatibility.yml)

## Choose what plays next

The [Traditional Chinese remote](src/ui_web/next/) requires a trusted LAN and a TIDAL account with playback access. Open `http://<host-address>:8081/` on the LAN. Keep this port off the public Internet. The host retains the queue when the browser closes. See [phone setup](INSTALL.md#手機控制) and the [Android installation page](https://extreme-remote.ga815647.chatgpt.site/).

The **⋯** menu offers **下一首播放** (Play next) and **加到佇列末尾** (Add to end of queue). Album, playlist and Mix actions preserve order, duplicates and unavailable entries. Moving an item in **接下來** (Up next) affects only the selected occurrence. Repeat one remains active until disabled. If the result is uncertain, check the queue before retrying. [Queue operations](README.beta.md#排好接下來的歌)

## License and service terms

Extreme derives from [SROVA](https://github.com/srova-music/player) and [hiresTI Music Player](https://github.com/yelanxin/hiresTI). The player is distributed under [GPLv3](LICENSE) and the Linux drivers under [GPLv2](drivers/l3/COPYING). See [third-party notices](NOTICE.md) and [individual licenses](licenses/).

This independent project is unaffiliated with TIDAL. [TIDAL’s developer documentation](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview) specifies its official Player module for third-party playback. Extreme uses a custom playback path. Separate authorization has not been verified. Review the [terms of use](https://tidal.com/terms) and assess risks to account and service access before use. The package includes no music, account or subscription.
