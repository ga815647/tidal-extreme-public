# A whole track in memory, one packet in flight

[Home](../README.md) · [繁體中文](PLAYBACK-DESIGN.md) · [Source map](ARCHITECTURE.en.md) · [Measurements](MEASUREMENTS.md)

One decision explains most of this player. I can wait a few seconds after picking a track. I don't want a slow download or a busy decoder to hold up the next audio packet once the music starts.

## Steady decoding · 穩轉

On my reference machine I finish the music cache reads and writes, line up the player's next actions and unmount the eMMC. The entire FLAC is in RAM before decoding begins. I try to leave the decoder alone until the whole track is ready as PCM.

Four minutes of stereo at 44.1 kHz takes about 81 MiB in 32-bit containers. At 192 kHz the same duration takes about 352 MiB. That's just the PCM. The operating system, compressed track and work in progress also need space.

## Steady playback · 穩播

The eMMC stays unmounted during playback on this RAM-boot setup. I still want to change tracks from my phone and fetch the next one ahead of time. Here's the compromise on the dual-core N4505.

| Core | Work on the reference setup |
| --- | --- |
| CPU 0 | USB audio output and DAC feedback, including the xHCI interrupt thread |
| CPU 1 | FLAC decoding before playback, Wi-Fi, prefetch into RAM and the phone interface |

This division leaves kernel work on CPU 0. [Four short samples](MEASUREMENTS.md#two-cores) show what was running during decoding and playback.

## Why try 1×1?

I first tried larger batches to reduce the number of times the CPU had to submit work. It worked, but I preferred listening to the one-packet version on my system. That left me with a different question. Can I make the work on each completion short and regular, even if it happens 8,000 times a second?

For this DAC, 1×1 means one audio OUT packet in a single outstanding request. The PCM stays in RAM and the DAC has its own internal buffering. The [driver walkthrough](ARCHITECTURE.en.md) explains how the host uses the latest rate feedback.

## What I'd like to hear from others

Where would you move work out of the playback interval? What would you measure to find the next source of irregular timing? Suggestions about the player, remote, Linux setup and measurement methods are all welcome in [Discussions](https://github.com/ga815647/tidal-extreme-public/discussions). Listening impressions are personal observations. They don't establish changes in analog output or clock jitter.
