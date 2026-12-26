# From a phone tap to a USB packet

[Home](../README.md) · [繁體中文](ARCHITECTURE.md) · [Detailed driver notes in Chinese](ENGINEERING.md)

![The remote controls the host. The driver binds pre-mapped PCM and receives independent DAC feedback.](images/l3-path.svg)

## Before the first packet

1. The phone sends a selection to the NUC. The host owns the queue and playback. Closing the browser leaves the player running.
2. For a stereo FLAC track, the host checks playback eligibility and the selected recording, fetches or reuses the compressed data, and prepares the whole track. The decoder packs signed samples into the high bits of interleaved 32-bit little-endian containers. One stereo frame takes eight bytes.
3. The host seals the PCM memory file and binds it through ALSA. Source Pages maps the data for DMA before starting. xHCI reads the original PCM pages. This avoids copying the payload first to the ALSA playback ring and then to a USB staging buffer. Queues and transfer descriptors still exist.

## During playback

Audio OUT and explicit feedback IN have separate, reusable transfer records. For this DAC the OUT service interval is 125 µs. IN returns four bytes about every 1 ms. One OUT request carries one isochronous packet. A packet can contain multiple frames and can require multiple transfer request blocks (TRBs).

![Earlier refill through USB core versus the L3 completion handler](images/xhci-refill.png)

On completion, the driver checks the endpoint, outstanding request, generation, tag, result and length. An accepted IN updates the effective rate. An OUT completion advances the confirmed PCM position. While playing, only the completed direction is rearmed. ALSA still handles setup and teardown. Other devices keep the ordinary Linux event path.

### What goes into the next OUT packet?

The rate starts at the nominal value. The driver uses the most recent valid feedback in Q16.16 frames per microframe. It carries the fractional part forward instead of rounding each packet independently.

```text
frames = (phase + q) >> 16
bytes  = min(8 * frames, remaining_bytes)
phase  = (phase + q) & 0xffff
```

At 44.1 kHz, starting at zero phase with q fixed at 361267 gives 5, 6, 5, 6 frames in the first four packets. This example illustrates the arithmetic. Feedback can change during the track.

### How does it locate the samples?

The mapping windows are 64 KiB wide and start 48 KiB apart. The 16 KiB overlap lets a packet near a window boundary fit in the selected mapping. The driver computes the address from the current window base and the byte offset within that window. It writes fresh TRBs to the ring, splitting a transfer at a 64 KiB DMA boundary when necessary, and rings the doorbell.

![PCM mapping windows and shared ranges](images/pcm-windows.svg)

### What happens on stop?

The driver checks a 16 ms deadline for OUT progress and valid feedback. This is a fault threshold. It tells us nothing about acoustic latency. Shutdown must account for outstanding work and callbacks before unmapping memory. If ownership cannot be established, the driver holds the resources until reboot.

## Source map

| Question | Start reading here |
| --- | --- |
| Where is the web remote? | [Rust remote](../src_rust/remote/web/src/lib.rs) · [Build](../REBUILD.md#rust-web-remote) |
| Who owns the selection and queue? | [Session service](../src/session_service.py) · [Track memory](../src/tidal_memory.py) |
| Where is FLAC converted? | [Native FLAC worker](../src_rust/native_flac_worker/main.rs) |
| How is PCM bound and progress checked? | [Rust PCM interface](../src_rust/rust_audio_core/src/pcm_direct.rs) · [ALSA binding](../drivers/l3/sound/usb/hs_alsa.h) |
| Which devices qualify? | [hs_profile and hs_ready](../drivers/l3/drivers/usb/host/hs_hcd.h) |
| Who handles a completed packet? | [hs_event and hs_publish](../drivers/l3/drivers/usb/host/hs_hcd.h) |
| How are frame counts and feedback validated? | [hs_length, hs_account and hs_receive_matched](../drivers/l3/drivers/usb/host/hs_flow.h) |

These links follow the current Git tree. For the exact 0.8.1 player and driver sources, use the [verified installation archive](../INSTALL.md#verify-and-extract).
