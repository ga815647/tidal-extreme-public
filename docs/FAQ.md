# Frequently asked questions

[Home](../README.md) · [Hardware checklist](COMPATIBILITY.md) · [Installation](../INSTALL.md)

### Is this a general-purpose Linux music player?

Extreme focuses on TIDAL on a dedicated headless host. The reference path uses a paired real-time kernel and USB drivers. The 0.8.1 Rust remote supports English and Traditional Chinese. Choose **Settings → Language** or open the remote with `?lang=en` or `?lang=zh-Hant` to override the saved language for one visit. The public build does not offer a local file library, Qobuz or Spotify.

### I have a D90SE. Am I ready to install?

Check the [controller, root port, revision and descriptors](COMPATIBILITY.md). Even another port on the same machine can change the result. A visible DAC in ALSA only establishes enumeration.

### Which file do I download?

Use the [0.8.1 installation tar](../INSTALL.md#verify-and-extract). The GitHub source ZIP at the release tag lacks the installer. The separate Linux archive is for rebuilding the matching kernel. Use the 13-wheel lock in the kit. Beta 1 uses 17 wheels.

### Where did the L3 badge go?

0.8.1 hides the ready badge beside the DAC. Open **Settings → Audio output → Current boot** to check the driver. Warnings still appear beside the DAC. A ready driver alone cannot prove that PCM frames are advancing.

### Is there a ready-to-flash disk image?

No. Start with a dedicated Debian 13 amd64 host and retain the original boot entry. Clean-install cold boot and recovery still need physical validation.

### Why the wait after pressing Play?

The reference FLAC path needs the compressed track, complete decoded PCM and DMA mappings before starting. Network speed, cache state, song length and sample rate all matter. On two roughly four-minute tracks, decoding after download took 2.1 s at 16/44.1 and 4.4 s at 24/192. Those examples exclude the download and are not a startup guarantee.

### Does 1×1 mean no buffering?

The entire PCM track is in memory. 1×1 only describes the audio OUT queue on the host. The DAC's internal buffering was not measured. [Packet arithmetic and transfer rings](ARCHITECTURE.en.md)

### Can I run the phone remote over the internet?

Keep port 8081 on the trusted LAN. The phone controls playback on the host. Closing the tab does not stop the track. [Stop and confirm release](../INSTALL.md#stop-and-return-to-debian)

### Why does a successful test still need a listening check?

A host can show the expected PCM format, advancing frame counts and a successful stop without proving analog output. Report the three checks and what you actually heard separately. Keep downstream volume and mute settings unchanged during checks.

### Can I help without this hardware?

Yes. Review the [driver walkthrough](ARCHITECTURE.en.md), try the synthetic snapshot in [DAC preflight](DAC-PREFLIGHT.md), suggest a measurement or report a mismatch. [Contributing](../CONTRIBUTING.md)
