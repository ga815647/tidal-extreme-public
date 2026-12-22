# What the NUC measured

[Home](../README.md) · [Design](DESIGN-PHILOSOPHY.md) · [Experiments](EXPERIMENTS.md)

These are recorded observations on a dual-core N4505 NUC connected through an HS02 to a D90SE. The tests span several **different drivers**. The host can tell us how many instructions retired and when Linux observed completions. We did not measure the DAC's internal FIFO, analog output or audible differences.

## Two cores

**21 Dec 2026 · 0.7.0-preview.1 reference setup.** Two 44.1 kHz tracks played in the same RAM boot. Each track contributed one sample during decoding and another after playback started. The numbers are raw retired instructions over the indicated windows. Decode windows cover part of each decode.

| Track / phase | Seconds | CPU 0 user | CPU 0 kernel | CPU 1 user | CPU 1 kernel | CPU 0 xHCI interrupts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A / decode | 0.364 | 0 | 81,913 | 2,318,956,860 | 86,201,955 | 0 |
| A / playback | 8.000 | 0 | 590,856,718 | 15,153 | 21,962,516 | 64,006 |
| B / decode | 0.520 | 0 | 69,565 | 3,204,332,969 | 87,696,943 | 0 |
| B / playback | 8.000 | 0 | 596,237,382 | 86,265 | 22,023,453 | 64,006 |

CPU 0 retired zero user-mode instructions in these four windows. It still ran kernel code. Two longer windows that included track changes counted 158,563 and 157,840 user-mode instructions on CPU 0. Interrupt counts include feedback and other controller activity.

## One slot per direction

**17 Dec · first native L3 IRQ trial, before the release candidate.** One reusable OUT and one IN on the physical NUC. The top row samples the middle of a track. The other traces cover selection through stop. The span column runs between the first and last successful OUT observations.

| Rate | Span | Successful OUT | IN completions | Longest gap between OUT completions | XRUNs |
| --- | ---: | ---: | ---: | ---: | ---: |
| 44.1 kHz | 3.000 s | 23,995 | 3,000 | 137 µs | 0 |
| 192 kHz | 4.357 s | 34,855 | 4,358 | 144 µs | 0 |
| 44.1 kHz | 4.729 s | 37,834 | 4,730 | 137 µs | 0 |

These short runs established that the hardware could run the design. A gap between host observations is different from the time to prepare a new request. No long-run reliability claim follows from these samples.

## Where the “10 µs” figure came from

**15 Dec · earlier 1×1 driver, before L3.** The timer ran from xHCI giving back an audio OUT request to the next enqueue on the same endpoint. Four groups, 16 windows of roughly four seconds, 502,935 matched pairs over the common audio range. Timestamp resolution was about 1 µs.

| Rate | Status queries per window | p99.99 | Observed max |
| --- | ---: | ---: | ---: |
| 44.1 kHz | 0 | 11 µs | 20 µs |
| 44.1 kHz | 6 | 11 µs | 24 µs |
| 192 kHz | 0 | 8 µs | 20 µs |
| 192 kHz | 6 | 9 µs | 13 µs |

The USB service interval is 125 µs. Subtracting 10 from 125 cannot establish scheduling headroom. Neither the hardware completion time nor the controller's deadline for the next request was observed. The L3 path also skips the old per-packet return and resubmit sequence, so its measurement points would have to change.

## Queue depth under load

**2 Dec · rc3 player with an experimental USB audio module.** Tests crossed 1–4 packets per request with 1–4 requests in flight. At 192 kHz, all 48 short runs (16 settings × radio off, idle Wi-Fi or active download) finished with the expected frame count, zero XRUNs and zero short transfers.

Two separate 120-second 1×1 runs with the radio off and with a sustained download each reached 23,040,017 frames with zero reported XRUNs. In another 130-second 1×1 window with Wi-Fi, browser and storage activity, the host logged 1,040,003 OUT completions and 5.18 GB of Wi-Fi traffic. The longest completion gap was 171 µs and the longest completion-to-resubmission interval was 51 µs.

## Larger batches

**29 Nov · historical 0.1.7 test, Linux 7.3.4 RT, 250 Hz.** Both configurations averaged rate feedback over the preceding second. At full depth, both queue 96 packets, about 12 ms of host-side audio. CPU time below is the mean of two 24-second windows from the interrupt thread's scheduler accounting. The p99.9 columns show the higher percentile from two separate 10-second trace windows.

| Rate (kHz) | 16×6 CPU ms/s | 24×4 CPU ms/s | 16×6 refill p99.9 | 24×4 refill p99.9 |
| ---: | ---: | ---: | ---: | ---: |
| 44.1 | 15.10 | 13.53 | 13.28 µs | 21.64 µs |
| 48 | 15.04 | 13.64 | 13.26 µs | 21.26 µs |
| 88.2 | 15.14 | 13.45 | 21.19 µs | 22.49 µs |
| 96 | 15.12 | 13.52 | 16.92 µs | 22.40 µs |
| 176.4 | 14.72 | 13.14 | 13.82 µs | 25.59 µs |
| 192 | 14.72 | 13.36 | 26.30 µs | 18.37 µs |

24×4 reduced interrupt-thread CPU time at all six rates. At five rates the p99.9 refill interval increased. Neither measurement predicts listening preference.

## Comparing another setup

Record the release, controller and port, DAC revision, kernel and loaded module pair, track format, feedback mode, queue geometry, competing work and trace settings. Report elapsed time, count, clock resolution and both ends of each interval. Separate startup, steady playback, transitions and stop. The [playback check](../INSTALL.md#check-playback) confirms forward progress only. An independent bus trace would help test on-wire timing.

These are summaries of earlier runs. The distribution does not include private traces, test music or every historical driver build.
